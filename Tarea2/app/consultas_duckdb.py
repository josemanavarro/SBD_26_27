import os
import boto3
import time
import duckdb
import io

MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "http://minio:9000")
MINIO_HOST = os.getenv("MINIO_HOST", "minio:9000")
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "admin")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "Alandalus2627")

def get_bucket_size(s3, bucket: str, prefix: str) -> int:
    total = 0
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            total += obj["Size"]
    return total


def connect_duckdb_s3() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(database=":memory:")
    con.execute("LOAD httpfs;")
    con.execute(f"""
        CREATE SECRET minio_secret (
            TYPE S3,
            KEY_ID '{MINIO_ACCESS_KEY}',
            SECRET '{MINIO_SECRET_KEY}',
            REGION 'eu-west-1',
            ENDPOINT '{MINIO_ENDPOINT}',
            USE_SSL 'false',
            URL_STYLE 'path'
        );
    """)
    return con

def print_table(title: str, cols: list[str], rows: list[tuple]):
    print(f"\n=== {title} ===")
    header = " | ".join(f"{c:<16}" for c in cols)
    print(header)
    print("-" * len(header))
    for r in rows:
        vals = [f"{v:,.2f}" if isinstance(v, float) else str(v) for v in r]
        print(" | ".join(f"{v:<16}" for v in vals))


def main():
    s3 = boto3.client(
        "s3",
        endpoint_url=os.getenv('MINIO_ENDPOINT'),
        aws_access_key_id=os.getenv('MINIO_ACCESS_KEY'),
        aws_secret_access_key=os.getenv('MINIO_SECRET_KEY'),
        region_name="eu-west-1"
    )

    # Para ir auditando los tamaños de ficheros y datos
    csv_bytes = get_bucket_size(s3, "bronze-raw", "ventas/ventas_raw.csv")
    pq_bytes = get_bucket_size(s3, "silver-curated", "silver/")
    ahorro = (1 - pq_bytes / csv_bytes) * 100
    
    print(f"[INFO] Tamaño en bruto {csv_bytes}")
    print(f"[INFO] Tamaño en curado {pq_bytes}")
    print(f"[INFO] Ahorro {ahorro}")

    con = connect_duckdb_s3()

    sql_bronze = """
        SELECT
            TRIM(categoria) AS categoria,
            COUNT(*) AS pedidos,
            ROUND(SUM(TRY_CAST(unidades AS DOUBLE) * TRY_CAST(precio_unitario AS DOUBLE)), 2) AS facturacion
            FROM read_csv_auto('s3://bronze-raw/ventas/ventas_raw.csv', all_varchar=true)            
            WHERE fecha_pedido LIKE '%2024%'
                AND TRY_CAST(unidades AS INT) > 0
                AND TRY_CAST(precio_unitario AS DOUBLE) > 0
            GROUP BY TRIM(categoria)
            ORDER BY facturacion DESC
        """

    sql_silver = """
        SELECT
            categoria,
            COUNT(*) AS pedidos,
            ROUND(SUM(importe_total), 2) AS facturacion
            FROM read_parquet('s3://silver-curated/ventas/**/*.parquet', hive_partitioning=true)            
            WHERE anio = 2024
            GROUP BY categoria
            ORDER BY facturacion DESC
    """

    t_inicio = time.perf_counter()
    res_bronze = con.execute(sql_bronze).fetchall()
    t_fin_bronze = (time.perf_counter() - t_inicio) * 1000

    t_inicio = time.perf_counter()
    res_silver = con.execute(sql_silver).fetchall()
    t_fin_silver = (time.perf_counter() - t_inicio) * 1000

    ahorro = t_fin_bronze / t_fin_silver

    print(f"[INFO] Tiempo de consulta en bronze {t_fin_bronze:.1f}")
    print(f"[INFO] Tiempo de consulta en silver {t_fin_silver:.1f}")
    print(f"[INFO] Factor de aceleración {ahorro:.2f}X")

    # Consulta 1: Facturación y nº pedidos Completado por año y categoría
    q1 = con.execute("""
        SELECT
            anio,
            categoria,
            COUNT(*) AS pedidos,
            ROUND(SUM(importe_total), 2) AS facturacion
        FROM read_parquet('s3://silver-curated/ventas/**/*.parquet', hive_partitioning=true)
        WHERE estado = 'Completado'
        GROUP BY anio, categoria
        ORDER BY anio ASC, facturacion DESC;
    """)
    print_table(
        "CONSULTA 1: Facturación por año y categoría (Completado)",
        [d[0] for d in q1.description],
        q1.fetchall(),
    )

    # Consulta 2: Top 3 ciudades por facturación en 2025 (Completado)
    q2 = con.execute("""
        SELECT
            ciudad,
            COUNT(*) AS pedidos,
            ROUND(SUM(importe_total), 2) AS facturacion
        FROM read_parquet('s3://silver-curated/ventas/**/*.parquet', hive_partitioning=true)
        WHERE anio = 2025 AND estado = 'Completado'
        GROUP BY ciudad
        ORDER BY facturacion DESC
        LIMIT 3;
    """)
    print_table(
        "CONSULTA 2: Top 3 ciudades en 2025 (Completado)",
        [d[0] for d in q2.description],
        q2.fetchall(),
    )

    # Consulta 3: Número de pedidos y ticket medio por canal y método de pago
    q3 = con.execute("""
        SELECT
            canal_venta,
            metodo_pago,
            COUNT(*) AS pedidos,
            ROUND(AVG(importe_total), 2) AS ticket_medio
        FROM read_parquet('s3://silver-curated/ventas/**/*.parquet', hive_partitioning=true)
        GROUP BY canal_venta, metodo_pago
        ORDER BY canal_venta, metodo_pago;
    """)
    print_table(
        "CONSULTA 3: Pedidos y ticket medio por canal y método de pago",
        [d[0] for d in q3.description],
        q3.fetchall(),
    )

    con.close()
    

if __name__ == "__main__":
    main()

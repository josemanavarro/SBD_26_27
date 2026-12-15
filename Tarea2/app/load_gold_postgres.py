import os
import duckdb
import psycopg2
from psycopg2.extras import execute_values

MINIO_HOST = os.getenv("MINIO_HOST", "minio:9000")
ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "admin")
SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "admin123")

PG_CONFIG = {
    "host": os.getenv("PG_HOST", "postgres"),
    "port": int(os.getenv("PG_PORT", "5432")),
    "dbname": os.getenv("PG_DB", "dwh_electronova"),
    "user": os.getenv("PG_USER", "dwh_user"),
    "password": os.getenv("PG_PASSWORD", "dwh_password"),
}

DDL_STAR_SCHEMA = """
DROP TABLE IF EXISTS fact_ventas;
DROP TABLE IF EXISTS dim_producto;
DROP TABLE IF EXISTS dim_tiempo;
DROP TABLE IF EXISTS dim_ubicacion;

CREATE TABLE dim_producto (
    sku        VARCHAR(20) PRIMARY KEY,
    producto   VARCHAR(120) NOT NULL,
    categoria  VARCHAR(60)  NOT NULL
);

CREATE TABLE dim_tiempo (
    fecha      DATE PRIMARY KEY,
    anio       INT NOT NULL,
    mes        INT NOT NULL,
    trimestre  INT NOT NULL
);

CREATE TABLE dim_ubicacion (
    ciudad_id  SERIAL PRIMARY KEY,
    ciudad     VARCHAR(60) UNIQUE NOT NULL
);

CREATE TABLE fact_ventas (
    id_pedido       VARCHAR(20) PRIMARY KEY,
    fecha           DATE NOT NULL REFERENCES dim_tiempo(fecha),
    sku             VARCHAR(20) NOT NULL REFERENCES dim_producto(sku),
    ciudad_id       INT NOT NULL REFERENCES dim_ubicacion(ciudad_id),
    cliente_hash    CHAR(64) NOT NULL,
    canal_venta     VARCHAR(30) NOT NULL,
    metodo_pago     VARCHAR(30) NOT NULL,
    estado          VARCHAR(20) NOT NULL,
    unidades        INT NOT NULL,
    precio_unitario NUMERIC(10, 2) NOT NULL,
    importe_total   NUMERIC(12, 2) NOT NULL
);
"""


def read_silver_with_duckdb():
    """Lee el dataset completo de Silver en MinIO aprovechando DuckDB."""
    con = duckdb.connect(":memory:")
    con.execute("LOAD httpfs;")
    con.execute(f"""
        CREATE SECRET minio_secret (
            TYPE S3,
            KEY_ID '{ACCESS_KEY}',
            SECRET '{SECRET_KEY}',
            REGION 'us-east-1',
            ENDPOINT '{MINIO_HOST}',
            USE_SSL false,
            URL_STYLE 'path'
        );
    """)
    df = con.execute("""
        SELECT
            id_pedido,
            CAST(fecha_pedido AS DATE) AS fecha,
            CAST(anio AS INT) AS anio,
            EXTRACT(MONTH FROM CAST(fecha_pedido AS DATE))::INT AS mes,
            EXTRACT(QUARTER FROM CAST(fecha_pedido AS DATE))::INT AS trimestre,
            sku,
            producto,
            categoria,
            ciudad,
            cliente_hash,
            canal_venta,
            metodo_pago,
            estado,
            unidades,
            precio_unitario,
            importe_total
        FROM read_parquet('s3://silver-curated/ventas/**/*.parquet', hive_partitioning=true)
    """).df()
    con.close()
    print(f"[READ SILVER] {len(df):,} registros leídos desde MinIO.")
    return df


def load_to_postgres(df):
    """Crea el esquema en estrella y carga dimensiones y tabla de hechos en PostgreSQL."""
    conn = psycopg2.connect(**PG_CONFIG)
    cur = conn.cursor()

    # 1. Crear tablas del esquema en estrella (idempotente)
    cur.execute(DDL_STAR_SCHEMA)

    # 2. Poblar dim_producto (20 productos únicos)
    dim_prod = df[["sku", "producto", "categoria"]].drop_duplicates(subset=["sku"])
    execute_values(
        cur,
        "INSERT INTO dim_producto (sku, producto, categoria) VALUES %s",
        list(dim_prod.itertuples(index=False, name=None)),
    )

    # 3. Poblar dim_tiempo (1.096 fechas únicas de 2023 a 2025)
    dim_time = df[["fecha", "anio", "mes", "trimestre"]].drop_duplicates(subset=["fecha"])
    execute_values(
        cur,
        "INSERT INTO dim_tiempo (fecha, anio, mes, trimestre) VALUES %s",
        list(dim_time.itertuples(index=False, name=None)),
    )

    # 4. Poblar dim_ubicacion (7 ciudades únicas) y recuperar el mapa ciudad -> ciudad_id
    ciudades = sorted(df["ciudad"].unique().tolist())
    execute_values(
        cur,
        "INSERT INTO dim_ubicacion (ciudad) VALUES %s",
        [(c,) for c in ciudades],
    )
    cur.execute("SELECT ciudad, ciudad_id FROM dim_ubicacion;")
    ciudad_map = dict(cur.fetchall())

    # 5. Poblar fact_ventas sustituyendo el texto 'ciudad' por su clave foránea 'ciudad_id'
    df["ciudad_id"] = df["ciudad"].map(ciudad_map)
    fact_cols = [
        "id_pedido", "fecha", "sku", "ciudad_id", "cliente_hash",
        "canal_venta", "metodo_pago", "estado", "unidades",
        "precio_unitario", "importe_total",
    ]
    execute_values(
        cur,
        """
        INSERT INTO fact_ventas (
            id_pedido, fecha, sku, ciudad_id, cliente_hash,
            canal_venta, metodo_pago, estado, unidades,
            precio_unitario, importe_total
        ) VALUES %s
        """,
        list(df[fact_cols].itertuples(index=False, name=None)),
        page_size=2000,
    )

    conn.commit()
    print(
        f"[LOAD GOLD] Carga completada en PostgreSQL (dwh_electronova):\n"
        f"  - dim_producto:  {len(dim_prod):,} filas\n"
        f"  - dim_tiempo:    {len(dim_time):,} filas\n"
        f"  - dim_ubicacion: {len(ciudades):,} filas\n"
        f"  - fact_ventas:   {len(df):,} filas"
    )
    cur.close()
    conn.close()


if __name__ == "__main__":
    df_silver = read_silver_with_duckdb()
    load_to_postgres(df_silver)


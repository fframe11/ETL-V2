"""Initialize the opt-in Render demo from the shipped, synthetic retail fixture."""
import logging
from pathlib import Path
from tempfile import SpooledTemporaryFile

from fastapi import UploadFile

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent


def initialize_database():
    from app.api.config import get_postgres_connection
    connection = get_postgres_connection()
    try:
        with connection.cursor() as cursor:
            for migration in ("02_init_metadata_store.sql", "04_init_async_jobs.sql"):
                cursor.execute((ROOT / "migrations" / migration).read_text(encoding="utf-8"))
        connection.commit()
    finally:
        connection.close()


async def initialize_demo():
    from app.api import whitebox
    initialize_database()
    # An existing upload belongs to the reviewer: restarting must never replace it.
    if not Path(whitebox.WORKING_DATASET_PATH).is_file():
        sample = ROOT / "seed" / "retail_orders.csv"
        with SpooledTemporaryFile(max_size=4 * 1024 * 1024) as buffer:
            buffer.write(sample.read_bytes())
            buffer.seek(0)
            upload = UploadFile(file=buffer, filename=sample.name)
            result = await whitebox.upload_csv_dataset(file=upload, table_name="retail_orders")
        if result.get("rows_ingested") != 10500:
            raise RuntimeError("The retail demo fixture must contain exactly 10,500 rows")
        logger.info("Prepared retail_orders: %s rows", result["rows_ingested"])
    # Reference tables are genuinely shipped data and make the optional join usable.
    for name in ("customers", "products", "stores"):
        sample = ROOT / "seed" / f"{name}.csv"
        if sample.is_file():
            whitebox._UPLOADED_DATASETS[name] = whitebox._read_uploaded_table(sample.name, sample.read_bytes())

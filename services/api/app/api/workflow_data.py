"""Publish the same completed workflow files to the catalog and BI readers."""
import json
import os
import tempfile
import threading
from pathlib import Path, PurePosixPath

import pandas as pd

MANIFEST = "completed_workflow.json"
FILES = {"active": "clean_dataset_run.csv", "review": "review_queue_run.csv", "quarantine": "quarantine_lake_run.csv"}
OUTPUT_LOCK = threading.RLock()


def output_directory():
    from .whitebox import OUTPUT_DIR
    return Path(OUTPUT_DIR)


def publish_completed_workflow(result, directory=None):
    directory = Path(directory) if directory is not None else output_directory()
    files = {}
    for layer, filename in FILES.items():
        path = directory / filename
        stat = path.stat()
        files[layer] = {"filename": filename, "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
    manifest = {"name": result["dataset_name"], "executed_at": result["executed_at"],
                "schema": result.get("schema", {}), "primary_key": result.get("primary_key"),
                "records": result["clean_rows"], "quality_score": result.get("raw_quality_score_pct"), "files": files}
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, suffix=".tmp", delete=False) as stream:
        json.dump(manifest, stream)
        temporary = stream.name
    os.replace(temporary, directory / MANIFEST)


def completed_workflow(directory=None):
    directory = Path(directory) if directory is not None else output_directory()
    try:
        manifest = json.loads((directory / MANIFEST).read_text(encoding="utf-8"))
        if not manifest.get("name") or not isinstance(manifest.get("files"), dict):
            return None
        for layer, filename in FILES.items():
            metadata = manifest["files"][layer]
            if metadata["filename"] != filename:
                return None
            stat = (directory / filename).stat()
            if stat.st_size != metadata["size"] or stat.st_mtime_ns != metadata["mtime_ns"]:
                return None  # A new execution is writing: never mix files from two runs.
        return manifest
    except (OSError, ValueError, KeyError, TypeError):
        return None


def read_completed_layer(folder_path):
    parts = PurePosixPath(str(folder_path)).parts
    if len(parts) != 4 or parts[1] != "data" or parts[2] not in FILES:
        return None
    with OUTPUT_LOCK:
        manifest = completed_workflow()
        if not manifest or parts[3] != manifest["name"]:
            return None
        return pd.read_csv(output_directory() / FILES[parts[2]])

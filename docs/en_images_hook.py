"""MkDocs hook for the English site: exposes docs/images/* under images/* without duplicating binaries in git."""

from __future__ import annotations

from pathlib import Path

from mkdocs.structure.files import File


def on_files(files, config):
    repo_root = Path(config["config_file_path"]).resolve().parent
    docs_root = repo_root / "docs"
    images_dir = docs_root / "images"
    if not images_dir.is_dir():
        return files

    existing = {f.src_uri for f in files}
    for img in sorted(images_dir.iterdir()):
        if not img.is_file():
            continue
        rel = f"images/{img.name}"
        if rel in existing:
            continue
        files.append(
            File(
                path=rel,
                src_dir=str(docs_root),
                dest_dir=config["site_dir"],
                use_directory_urls=config["use_directory_urls"],
            )
        )
    return files

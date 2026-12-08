"""Small, shared runtime for the production uploader and isolated preview."""

from pathlib import Path

import modal

import publication_volume as store
from image_filters import should_exclude_from_image
from pages_publication import publish_pages

publication_volume = modal.Volume.from_name(store.VOLUME_NAME)
publication_readonly = publication_volume.with_mount_options(read_only=True)
publication_mount = {str(store.ROOT): publication_readonly}


def uploader_image(quant_root):
    root = Path(quant_root)
    image = (
        modal.Image.from_registry("node:22-bookworm-slim", add_python="3.11")
        .run_commands("npm install --global wrangler@4.158.0")
        .apt_install("ca-certificates")
        .env({"SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt"})
        .run_commands('python -c "import ssl; assert ssl.create_default_context().cert_store_stats()[\x27x509_ca\x27]"')
    )
    for name in ("code", "website", "docs", "data/strategy_releases"):
        image = image.add_local_dir(
            str(root / name), f"/root/pages_checkout/quant/{name}", ignore=should_exclude_from_image
        )
    for name in ("pages_modal_runtime", "pages_publication", "publication_volume", "image_filters"):
        image = image.add_local_file(root / "code" / "ops" / f"{name}.py", f"/root/{name}.py")
    return image


def volume_publish(
    session_date: str,
    usage_date: str,
    provider_digest: str = "",
    preview: bool = False,
    signal_files_sha256: str = "",
    snapshot_sha256: str = "",
):
    # Each upload uses a fresh container. Its mount sees the coordinator's
    # final commit, without giving the restricted function a Modal API token.
    return publish_pages(session_date, usage_date, provider_digest, preview, signal_files_sha256, snapshot_sha256)

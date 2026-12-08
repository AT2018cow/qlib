"""One attached, preview-only Pages upload. Never deploy this test app."""

import json
from pathlib import Path

import modal

from pages_modal_runtime import publication_mount, uploader_image, volume_publish
from pages_publication import UPLOAD_TIMEOUT_SECONDS

app = modal.App("qlib-pages-preview")
quant = next(
    (parent for parent in Path(__file__).resolve().parents if (parent / "code" / "quant_bootstrap.py").is_file()),
    Path("/root/pages_checkout/quant"),
)


@app.function(
    image=uploader_image(quant),
    volumes=publication_mount,
    secrets=[modal.Secret.from_name("pages-publish", required_keys=["CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN"])],
    cpu=1,
    memory=2048,
    max_containers=1,
    retries=0,
    restrict_modal_access=True,
    single_use_containers=True,
    timeout=UPLOAD_TIMEOUT_SECONDS,
)
def preview(session_date: str, usage_date: str, snapshot_sha256: str) -> str:
    return json.dumps(
        volume_publish(session_date, usage_date, preview=True, snapshot_sha256=snapshot_sha256),
        ensure_ascii=False,
    )

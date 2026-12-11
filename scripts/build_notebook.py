"""Build hash-pinned Colab notebook (notebooks/AI_Job_Hunter_Colab_Agent.ipynb) and code-only bundle."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
BUNDLE_FILENAME = "ai_job_hunter_bundle.zip"
MANIFEST_FILENAME = "bundle_manifest.json"
NOTEBOOK_FILENAME = "AI_Job_Hunter_Colab_Agent.ipynb"

INCLUDED_DIRS = ("src", "dashboard")
INCLUDED_FILES = ("requirements.txt",)
EXCLUDED_DIR_NAMES = {
    "__pycache__",
    ".git",
    ".venv",
    "venv",
    "tests",
    "notebooks",
    "dist",
    "reference",
    "backups",
    "Profile",
    "applications",
    "checkpoints",
    "state",
    "output",
}
EXCLUDED_SUFFIXES = {".pyc", ".pyo", ".xlsx", ".ipynb"}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def collect_bundle_files(root: Path) -> list[tuple[str, Path]]:
    """Collect only code/UI/dependency files; never include Profile, secrets, or runtime data."""
    root = Path(root).resolve()
    items: list[tuple[str, Path]] = []

    for rel_file in INCLUDED_FILES:
        candidate = root / rel_file
        if not candidate.is_file():
            raise FileNotFoundError(f"Required bundle file missing: {candidate}")
        items.append((Path(rel_file).as_posix(), candidate))

    for dir_name in INCLUDED_DIRS:
        base = root / dir_name
        if not base.is_dir():
            raise FileNotFoundError(f"Required bundle directory missing: {base}")
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(root)
            if any(part in EXCLUDED_DIR_NAMES for part in rel.parts):
                continue
            if path.suffix.lower() in EXCLUDED_SUFFIXES:
                continue
            if path.name.startswith("."):
                continue
            items.append((rel.as_posix(), path))

    items.sort(key=lambda pair: pair[0])
    return items


def compute_code_fingerprint(file_hashes: dict[str, str]) -> str:
    lines = "".join(f"{path}:{digest}\n" for path, digest in sorted(file_hashes.items()))
    return hashlib.sha256(lines.encode("utf-8")).hexdigest()


def build_code_bundle(root: Path, bundle_dir: Path) -> dict:
    """Create deterministic code-only zip bundle and bundle_manifest.json."""
    root = Path(root).resolve()
    bundle_dir = Path(bundle_dir).resolve()
    bundle_dir.mkdir(parents=True, exist_ok=True)

    files = collect_bundle_files(root)
    file_hashes: dict[str, str] = {}
    bundle_path = bundle_dir / BUNDLE_FILENAME

    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_posix, src_path in files:
            raw = src_path.read_bytes()
            file_hashes[rel_posix] = _sha256_bytes(raw)
            info = zipfile.ZipInfo(rel_posix, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, raw)

    code_fingerprint = compute_code_fingerprint(file_hashes)
    bundle_sha256 = _sha256_file(bundle_path)
    manifest = {
        "schema_version": "bundle.v1",
        "bundle_filename": BUNDLE_FILENAME,
        "notebook_filename": NOTEBOOK_FILENAME,
        "bundle_sha256": bundle_sha256,
        "code_fingerprint": code_fingerprint,
        "file_count": len(file_hashes),
        "files": file_hashes,
    }
    manifest_path = bundle_dir / MANIFEST_FILENAME
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


def verify_bundle(
    bundle_zip: Path,
    manifest_path: Path,
    extract_dir: Path,
    *,
    expected_bundle_sha256: str,
    expected_code_fingerprint: str,
) -> dict:
    """Verify hash-pinned bundle archive, manifest, and extracted files."""
    bundle_zip = Path(bundle_zip)
    manifest_path = Path(manifest_path)
    extract_dir = Path(extract_dir)

    if not bundle_zip.is_file():
        raise FileNotFoundError(f"Missing bundle zip: {bundle_zip}")
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing bundle manifest: {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("bundle_sha256") != expected_bundle_sha256:
        raise RuntimeError(
            "bundle_manifest.json bundle_sha256 does not match notebook pin."
        )
    if manifest.get("code_fingerprint") != expected_code_fingerprint:
        raise RuntimeError(
            "bundle_manifest.json code_fingerprint does not match notebook pin."
        )

    actual_bundle_sha = _sha256_file(bundle_zip)
    if actual_bundle_sha != expected_bundle_sha256:
        raise RuntimeError(
            f"Bundle zip SHA-256 mismatch: expected {expected_bundle_sha256}, got {actual_bundle_sha}."
        )

    file_hashes = manifest.get("files") or {}
    actual_fp = compute_code_fingerprint(file_hashes)
    if actual_fp != expected_code_fingerprint:
        raise RuntimeError("Manifest files map does not match code_fingerprint.")

    extract_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(bundle_zip, "r") as zf:
        zf_names = sorted(n for n in zf.namelist() if not n.endswith("/"))
        if zf_names != sorted(file_hashes):
            raise RuntimeError("Bundle archive contents differ from bundle_manifest.json.")
        for name in zf_names:
            target = (extract_dir / name).resolve()
            if not target.is_relative_to(extract_dir.resolve()):
                raise RuntimeError(f"Unsafe zip path: {name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            data = zf.read(name)
            if _sha256_bytes(data) != file_hashes[name]:
                raise RuntimeError(f"Corrupted file inside bundle: {name}")
            target.write_bytes(data)

    for rel, expected_digest in file_hashes.items():
        extracted = extract_dir / rel
        if not extracted.is_file() or _sha256_file(extracted) != expected_digest:
            raise RuntimeError(f"Extracted file hash mismatch: {rel}")

    return manifest


def _md_cell(text: str) -> dict:
    return {
        "cell_type": "markdown",
        "metadata": {},
        "source": [line + "\n" for line in text.rstrip("\n").splitlines()],
    }


def _code_cell(code: str) -> dict:
    return {
        "cell_type": "code",
        "execution_count": None,
        "metadata": {},
        "outputs": [],
        "source": [line + "\n" for line in code.rstrip("\n").splitlines()],
    }


def build_notebook_document(manifest: dict) -> dict:
    """Create the thin Colab notebook JSON pinned to the code bundle hashes."""
    bundle_sha = manifest["bundle_sha256"]
    code_fp = manifest["code_fingerprint"]

    intro_md = """# AI Job Hunter — Google Colab Runtime

Notebook này được sinh tự động bởi `scripts/build_notebook.py` (không sửa tay `.ipynb`) và được **hash-pin** với `ai_job_hunter_bundle.zip` qua `bundle_manifest.json`.

Luồng vận hành theo `SPEC.md`:
1. Kiểm tra hash bundle & cài `requirements.txt`
2. Mount Google Drive, chọn FCC NVIDIA/OpenRouter, duyệt Secret và kiểm tra JSON
3. Tổng hợp Profile từ `/content/drive/MyDrive/AI_Agents(2)/Profile` & xác nhận `confirm_profile()`
4. Chạy hoặc resume `JobHunterPipeline` (lưu kết quả/checkpoint/Excel tại `/content/drive/MyDrive/AI_Agents(2)/output`)"""

    cell1_md = """## Bước 1 — Mount Drive, Verify hash bundle & cài `requirements.txt`
Tự động đọc trực tiếp `dist/ai_job_hunter_bundle.zip` và `dist/bundle_manifest.json` đã đồng bộ sẵn trên Drive (`/content/drive/MyDrive/AI_Agents(2)/dist`), không cần copy sang thư mục khác."""

    cell1_code = f'''# Cell 1: Mount Drive (if on Colab), verify hash-pinned code bundle & install requirements.txt
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import zipfile

try:
    from google.colab import drive  # type: ignore
    drive.mount("/content/drive")
except ImportError:
    pass

EXPECTED_BUNDLE_SHA256 = "{bundle_sha}"
EXPECTED_CODE_FINGERPRINT = "{code_fp}"
RUNTIME_DIR = Path("/content/ai_job_hunter_runtime")

# Optional: set explicit folder containing ai_job_hunter_bundle.zip and bundle_manifest.json
BUNDLE_DIR_OVERRIDE = ""

candidate_dirs = [
    *( [Path(BUNDLE_DIR_OVERRIDE)] if BUNDLE_DIR_OVERRIDE else [] ),
    Path("/content/drive/MyDrive/AI_Agents(2)/dist"),
    Path("dist"),
    Path("/content"),
    Path("."),
]

bundle_dir = next(
    (d for d in candidate_dirs if (d / "ai_job_hunter_bundle.zip").is_file() and (d / "bundle_manifest.json").is_file()),
    None,
)
if bundle_dir is None:
    raise FileNotFoundError(
        "Không tìm thấy ai_job_hunter_bundle.zip và bundle_manifest.json trong "
        "/content/drive/MyDrive/AI_Agents(2)/dist (hoặc dist/ / /content)."
    )

bundle_zip = bundle_dir / "ai_job_hunter_bundle.zip"
manifest_path = bundle_dir / "bundle_manifest.json"
manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

if manifest.get("bundle_sha256") != EXPECTED_BUNDLE_SHA256:
    raise RuntimeError("Sai bundle_sha256 trong bundle_manifest.json (không khớp notebook).")
if manifest.get("code_fingerprint") != EXPECTED_CODE_FINGERPRINT:
    raise RuntimeError("Sai code_fingerprint trong bundle_manifest.json (không khớp notebook).")

actual_zip_sha = hashlib.sha256(bundle_zip.read_bytes()).hexdigest()
if actual_zip_sha != EXPECTED_BUNDLE_SHA256:
    raise RuntimeError(f"Bundle zip bị thay đổi hoặc hỏng: {{actual_zip_sha}} != {{EXPECTED_BUNDLE_SHA256}}")

file_hashes = manifest.get("files") or {{}}
fp_lines = "".join(f"{{k}}:{{v}}\\n" for k, v in sorted(file_hashes.items()))
if hashlib.sha256(fp_lines.encode("utf-8")).hexdigest() != EXPECTED_CODE_FINGERPRINT:
    raise RuntimeError("Bảng hash file trong manifest không khớp code_fingerprint.")

RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
with zipfile.ZipFile(bundle_zip, "r") as zf:
    names = sorted(n for n in zf.namelist() if not n.endswith("/"))
    if names != sorted(file_hashes):
        raise RuntimeError("Danh sách file trong zip không khớp manifest.")
    for name in names:
        target = (RUNTIME_DIR / name).resolve()
        if not target.is_relative_to(RUNTIME_DIR.resolve()):
            raise RuntimeError(f"Đường dẫn zip không hợp lệ: {{name}}")
        data = zf.read(name)
        if hashlib.sha256(data).hexdigest() != file_hashes[name]:
            raise RuntimeError(f"Sai hash file trong bundle: {{name}}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "-r", str(RUNTIME_DIR / "requirements.txt")])
print("Verified bundle OK:", EXPECTED_CODE_FINGERPRINT[:12], "| Runtime:", RUNTIME_DIR)'''

    cell2_md = """## Bước 2 — FCC trong cùng runtime, Approval Gate & kiểm tra JSON
Chỉ cần key của provider được chọn: `NVIDIA_NIM_API_KEY` hoặc `OPENROUTER_API_KEY`.
Bật Notebook access trong Colab Secrets. Không cần chạy notebook FCC riêng.
Mặc định NVIDIA theo cấu hình FCC bạn đã thử thành công; có thể chọn OpenRouter rõ ràng.
Cell này cài FCC, đọc Secret và gọi một request JSON thật SAU khi bạn gõ APPROVE.
Nếu kiểm tra thất bại, dừng trước khi đọc Profile; không tự chuyển provider/model.
Đổi key: chạy lại cell để khởi động lại server do cell này tạo. Nếu có server cũ từ
notebook khác trên cổng 8082, khởi động lại phiên Colab rồi chạy notebook chính từ đầu.
Lần đầu mục tiêu 500 vị trí; các lần sau 200 vị trí mới. Đổi API không xoá lịch sử/resume.
500 vị trí không đồng nghĩa 500 API calls; xử lý hồ sơ có thể cần nhiều calls hơn."""

    cell2_code = '''# Cell 2: Explicit FCC provider, approval, then synthetic live preflight
import os
from pathlib import Path
from google.colab import drive, userdata
from src.config import load_config
from src.agents.fcc_runtime import prepare_fcc_pipeline, SUGGESTED_MODELS

os.environ["TEAMSOCLO_TIMEOUT_SECONDS"] = "600"

# Clear a previous pipeline before any setup operation can fail.
pipeline = None
drive.mount("/content/drive")
FCC_PROVIDER = "nvidia"  # Change explicitly to "openrouter" if desired.
FCC_MODEL = SUGGESTED_MODELS[FCC_PROVIDER]  # Or enter a verified FCC model ID.
config = load_config()
PROFILE_DIR = Path(config.paths.colab_profile_dir)
OUTPUT_DIR = Path(config.paths.colab_output_dir)
print("FCC provider:", FCC_PROVIDER, "| Model:", FCC_MODEL)
print("Output dir:", OUTPUT_DIR)
approval_input = input("Gõ APPROVE để cài FCC, đọc Secret đã chọn và chạy API thật: ").strip()
pipeline, fcc_report = prepare_fcc_pipeline(
    config, provider=FCC_PROVIDER, model=FCC_MODEL,
    approval=approval_input, secret_reader=userdata.get,
)
config = pipeline.config
print(fcc_report)
print("FCC JSON preflight OK. Tiếp tục bước xác nhận Profile.")'''

    cell3_md = """## Bước 3 — Tổng hợp Profile & xác nhận `confirm_profile()`
Chuyên gia đọc `/content/drive/MyDrive/AI_Agents(2)/Profile`, tổng hợp ngành, kiến thức cốt lõi, chuyên ngành, điểm mạnh và khoảng trống để bạn xác nhận trước lượt tìm đầu."""

    cell3_code = '''# Cell 3: Synthesize Profile & require explicit user confirmation
import json

if pipeline is None:
    raise RuntimeError("Chạy thành công bước FCC và JSON preflight trước.")

profile_summary = pipeline.synthesize_profile_for_confirmation(approval_run_id="*")
print("=== TỔNG HỢP PROFILE ===")
print(json.dumps({
    "profile_digest": profile_summary["profile_digest"],
    "disciplines": profile_summary["disciplines"],
    "core_knowledge": profile_summary["core_knowledge"],
    "specializations": profile_summary["specializations"],
    "strengths": profile_summary["strengths"],
    "gaps": profile_summary["gaps"],
    "confirmed_by_user": profile_summary["confirmed_by_user"],
    "pending_changes": profile_summary.get("pending_changes", []),
}, ensure_ascii=False, indent=2))

if not profile_summary["confirmed_by_user"]:
    ans = input("Gõ CONFIRM để xác nhận bản tổng hợp Profile này là chính xác: ").strip()
    if ans != "CONFIRM":
        raise RuntimeError("Người dùng chưa xác nhận Profile; dừng trước bước tìm kiếm.")
    user_note = input("Ghi chú bổ sung (Enter để bỏ qua): ").strip()
    confirmed = pipeline.confirm_profile(
        expected_digest=profile_summary["profile_digest"],
        user_notes=user_note,
    )
    print("Đã xác nhận Profile lúc:", confirmed["confirmed_at"])
else:
    print("Profile đã được xác nhận trước đó:", profile_summary["confirmed_at"])'''

    cell4_md = """## Bước 4 — Chạy hoặc Resume `JobHunterPipeline`
Nếu phiên Colab trước bị ngắt, nhập `RESUME_RUN_ID` (hoặc đặt `AUTO_RESUME_LATEST = True`) để chạy tiếp phần còn dở mà không làm lại phần đã xong."""

    cell4_code = '''# Cell 4: Verify Profile has not drifted since Cell 3, then run or resume pipeline
import json
from src.agents import ProfileConfirmationRequiredError

try:
    pipeline.profile_store.require_confirmed(profile_dir=PROFILE_DIR)
except ProfileConfirmationRequiredError as exc:
    raise RuntimeError(
        f"CẢNH BÁO LỆCH PROFILE: {exc} "
        "Vui lòng chạy lại Cell 3 để tổng hợp và xác nhận Profile mới trước khi chạy Cell 4."
    ) from None

RESUME_RUN_ID = ""
AUTO_RESUME_LATEST = True

# Tùy chọn: điền danh sách keyword để SourceFinder tìm trực tiếp web đại học, công ty (ATS) & LinkedIn qua Serper.dev
# (Hoặc lưu tại output/search_keywords.json). Gắn SERPER_API_KEY (và tùy chọn SERPER_API_KEY_2) trong Colab Secrets.
SEARCH_KEYWORDS = []  # Ví dụ: ["Urban Energy", "District Heating", "Smart Cities", "GIS Python"]

def _read_serper_keys():
    keys = []
    for name in ("SERPER_API_KEY", "SERPER_API_KEY_2"):
        try:
            val = userdata.get(name) if "userdata" in globals() and userdata is not None else ""
        except Exception:
            val = ""
        if val and str(val).strip():
            keys.append(str(val).strip())
    return keys

pipeline.configure_search(keywords=SEARCH_KEYWORDS, serper_keys_provider=_read_serper_keys)

resume_id = RESUME_RUN_ID.strip() or None
if resume_id is None and AUTO_RESUME_LATEST:
    latest = pipeline.checkpoint_mgr.load_latest()
    if latest and latest.get("status") in {"RUNNING", "PARTIAL", "INTERRUPTED"}:
        print(f"Phát hiện phiên chạy chưa hoàn tất: {latest['run_id']} ({latest['status']})")
        choice = input("Gõ RESUME để chạy tiếp phiên này (hoặc Enter để tạo lượt chạy mới): ").strip()
        if choice.upper() == "RESUME":
            resume_id = latest["run_id"]

result = pipeline.run(resume_run_id=resume_id)
print("=== KẾT QUẢ LƯỢT CHẠY ===")
print(json.dumps({
    "run_id": result["run_id"],
    "status": result["status"],
    "discovery_summary": result.get("discovery_summary"),
    "excel_report": result.get("excel_report"),
    "api_calls": result.get("api_calls"),
    "usage_totals": result.get("usage_totals"),
}, ensure_ascii=False, indent=2))
print("File Excel dùng chung:", OUTPUT_DIR / config.paths.workbook_filename)
print("Sau khi Drive đồng bộ về máy, mở dashboard bằng:")
print("  python scripts/run_dashboard.py --data-dir <duong_dan_output_dong_bo> --open")'''

    return {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "kernelspec": {
                "display_name": "Python 3",
                "language": "python",
                "name": "python3",
            },
            "language_info": {
                "name": "python",
                "version": "3.12",
            },
            "ai_job_hunter": {
                "bundle_filename": BUNDLE_FILENAME,
                "bundle_sha256": bundle_sha,
                "code_fingerprint": code_fp,
            },
        },
        "cells": [
            _md_cell(intro_md),
            _md_cell(cell1_md),
            _code_cell(cell1_code),
            _md_cell(cell2_md),
            _code_cell(cell2_code),
            _md_cell(cell3_md),
            _code_cell(cell3_code),
            _md_cell(cell4_md),
            _code_cell(cell4_code),
        ],
    }


def build_all(
    root: Path = ROOT,
    *,
    notebook_path: Path | None = None,
    bundle_dir: Path | None = None,
) -> dict:
    """Build code bundle, bundle_manifest.json, and hash-pinned .ipynb notebook."""
    root = Path(root).resolve()
    target_bundle_dir = Path(bundle_dir) if bundle_dir else (root / "dist")
    target_nb = Path(notebook_path) if notebook_path else (root / "notebooks" / NOTEBOOK_FILENAME)

    manifest = build_code_bundle(root, target_bundle_dir)
    notebook_doc = build_notebook_document(manifest)
    target_nb.parent.mkdir(parents=True, exist_ok=True)
    target_nb.write_text(
        json.dumps(notebook_doc, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return {
        "notebook_path": str(target_nb),
        "bundle_zip": str(target_bundle_dir / BUNDLE_FILENAME),
        "manifest_path": str(target_bundle_dir / MANIFEST_FILENAME),
        "bundle_sha256": manifest["bundle_sha256"],
        "code_fingerprint": manifest["code_fingerprint"],
        "file_count": manifest["file_count"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--notebook-out", type=Path, default=None)
    parser.add_argument("--bundle-dir", type=Path, default=None)
    args = parser.parse_args(argv)

    result = build_all(
        args.root,
        notebook_path=args.notebook_out,
        bundle_dir=args.bundle_dir,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

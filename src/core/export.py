"""Offline, feedback-preserving 3-sheet Excel exporter (All_Jobs, Shortlist, Low_Match)."""
from __future__ import annotations

from datetime import date
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

from src.config import (
    DEFAULT_WORKBOOK_FILENAME,
    LOW_MATCH_MAX_SCORE,
    LOW_MATCH_MIN_SCORE,
    SHEET_ALL_JOBS,
    SHEET_LOW_MATCH,
    SHEET_SHORTLIST,
    SHEET_SOURCES,
)
from .evidence import digest
from .feedback import DECISIONS, FIELDS, STATUSES, merge_feedback, read_feedback

ALL_JOBS_HEADERS = [
    'Job ID',
    'Công ty',
    'Vị trí',
    'Loại cơ hội',
    'Hướng nghề',
    'Địa điểm',
    'Giáo sư / Nhóm',
    'Trạng thái tuyển',
    'Điểm phù hợp (%)',
    'Shortlist',
    'Lý do chọn / loại',
    'Mức độ chưa chắc chắn',
    'Thông tin thiếu',
    'Tiêu chí công bố',
    'Nhận định expert',
    'Hạn ứng tuyển',
    'Link nguồn',
    'Phương thức nộp',
    'Link ứng tuyển',
    'Kiểm tra ngày',
    'Trạng thái hồ sơ',
    'Số vòng Writer-Reviewer',
    'Kết luận Reviewer',
    'Thư mục hồ sơ',
    'Quyết định của bạn',
    'Ghi chú của bạn',
    'Trạng thái ứng tuyển của bạn',
]

SHORTLIST_HEADERS = [
    'Job ID',
    'Công ty',
    'Vị trí',
    'Loại cơ hội',
    'Địa điểm',
    'Điểm phù hợp (%)',
    'Lý do shortlist',
    'Trạng thái tuyển',
    'Hạn ứng tuyển',
    'Phương thức nộp',
    'Link ứng tuyển',
    'Trạng thái hồ sơ',
    'Số vòng Writer-Reviewer',
    'Kết luận Reviewer',
    'Thư mục hồ sơ',
    'Quyết định của bạn',
    'Ghi chú của bạn',
    'Mở dòng All_Jobs',
]

LOW_MATCH_HEADERS = [
    'Job ID',
    'Công ty',
    'Vị trí',
    'Loại cơ hội',
    'Địa điểm',
    'Điểm phù hợp (%)',
    'Lý do loại',
    'Mức độ chưa chắc chắn',
    'Trạng thái tuyển',
    'Link nguồn',
    'Mở dòng All_Jobs',
]

SOURCES_HEADERS = [
    'Source ID',
    'Tên nguồn',
    'Quốc gia / Khu vực',
    'Loại nguồn',
    'Phạm vi',
    'URL',
    'Trạng thái',
    'Vị trí lấy được',
    'Vị trí mới',
    'Trang đã quét',
    'HTTP Status',
    'Ghi chú',
]

USER_HEADER_TO_FIELD = {
    'Quyết định của bạn': 'decision',
    'Ghi chú của bạn': 'comments',
    'Trạng thái ứng tuyển của bạn': 'application_status',
}
USER_COL_INDICES = {
    ALL_JOBS_HEADERS.index(header) + 1: field
    for header, field in USER_HEADER_TO_FIELD.items()
}


def text_cell(cell, value):
    """Write untrusted strings as literal text, including leading =, +, -, @."""
    cell.value = '' if value is None else str(value)
    cell.data_type = 's'


def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + '\n'


def parse_match_score(value) -> float | None:
    """Parse 0-100 match score from number or '12%' string; return None if absent."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith('%'):
        text = text[:-1].strip()
    try:
        return float(text)
    except ValueError:
        return None


def is_low_match_score(value) -> bool:
    """Return True if score falls in the SPEC.md Low_Match band (0-15%)."""
    score = parse_match_score(value)
    return score is not None and LOW_MATCH_MIN_SCORE <= score <= LOW_MATCH_MAX_SCORE


def is_shortlisted_flag(value) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value or '').strip().casefold()
    return text in {'có', 'co', 'yes', 'true', '1', 'shortlist', 'selected'}


def format_score(value) -> str:
    score = parse_match_score(value)
    if score is None:
        return ''
    if score.is_integer():
        return str(int(score))
    return f'{score:.1f}'


def normalize_job_record(job: dict) -> dict:
    """Normalize a job dictionary to canonical All_Jobs field keys."""
    uid = str(job.get('job_uid') or job.get('job_id') or job.get('Job ID') or '').strip()
    if not uid:
        raise ValueError('Job record missing job_uid / Job ID')
    tracks = job.get('tracks')
    if isinstance(tracks, (list, tuple)):
        tracks_str = '; '.join(str(t) for t in tracks if t)
    else:
        tracks_str = str(tracks or job.get('Hướng nghề') or '')
    shortlist_val = job.get('shortlisted')
    if shortlist_val is None:
        shortlist_val = job.get('Shortlist')
    shortlist_label = 'Có' if is_shortlisted_flag(shortlist_val) else 'Không'

    score_raw = job.get('fit_score')
    if score_raw is None:
        score_raw = job.get('Điểm phù hợp (%)')

    rounds_raw = job.get('review_rounds')
    if rounds_raw is None:
        rounds_raw = job.get('Số vòng Writer-Reviewer')

    return {
        'Job ID': uid,
        'Công ty': str(job.get('employer') or job.get('organization') or job.get('Công ty') or ''),
        'Vị trí': str(job.get('title') or job.get('Vị trí') or ''),
        'Loại cơ hội': str(job.get('role_type') or job.get('opportunity_type') or job.get('Loại cơ hội') or ''),
        'Hướng nghề': tracks_str,
        'Địa điểm': str(job.get('country') or job.get('location') or job.get('Địa điểm') or ''),
        'Giáo sư / Nhóm': str(job.get('professor_or_group') or job.get('professor') or job.get('lab') or job.get('Giáo sư / Nhóm') or ''),
        'Trạng thái tuyển': str(job.get('posting_status') or job.get('current_availability') or job.get('Trạng thái tuyển') or ''),
        'Điểm phù hợp (%)': format_score(score_raw),
        'Shortlist': shortlist_label,
        'Lý do chọn / loại': str(job.get('match_reason') or job.get('fit_reason') or job.get('Lý do chọn / loại') or ''),
        'Mức độ chưa chắc chắn': str(job.get('uncertainty') or job.get('Mức độ chưa chắc chắn') or ''),
        'Thông tin thiếu': str(job.get('missing_info') or job.get('required_gaps') or job.get('Thông tin thiếu') or ''),
        'Tiêu chí công bố': str(job.get('published_criteria') or job.get('Tiêu chí công bố') or ''),
        'Nhận định expert': str(job.get('expert_assessment') or job.get('Nhận định expert') or ''),
        'Hạn ứng tuyển': str(job.get('deadline') or job.get('deadline_at') or job.get('Hạn ứng tuyển') or ''),
        'Link nguồn': str(job.get('source_url') or job.get('Link nguồn') or ''),
        'Phương thức nộp': str(job.get('application_method') or job.get('Phương thức nộp') or ''),
        'Link ứng tuyển': str(job.get('application_url') or job.get('canonical_apply_url') or job.get('Link ứng tuyển') or ''),
        'Kiểm tra ngày': str(job.get('checked_date') or job.get('last_checked_at') or job.get('Kiểm tra ngày') or ''),
        'Trạng thái hồ sơ': str(job.get('package_status') or job.get('Trạng thái hồ sơ') or 'Chưa tạo'),
        'Số vòng Writer-Reviewer': '' if rounds_raw is None or rounds_raw == '' else str(rounds_raw),
        'Kết luận Reviewer': str(job.get('reviewer_verdict') or job.get('Kết luận Reviewer') or ''),
        'Thư mục hồ sơ': str(job.get('package_dir') or job.get('Thư mục hồ sơ') or ''),
        'Quyết định của bạn': str(job.get('decision') or job.get('Quyết định của bạn') or ''),
        'Ghi chú của bạn': str(job.get('comments') or job.get('Ghi chú của bạn') or ''),
        'Trạng thái ứng tuyển của bạn': str(job.get('application_status') or job.get('Trạng thái ứng tuyển của bạn') or ''),
    }


def read_all_jobs_rows(workbook) -> list[dict[str, str]]:
    """Read normalized row dicts from All_Jobs sheet."""
    if SHEET_ALL_JOBS not in workbook.sheetnames:
        raise ValueError(f'Missing {SHEET_ALL_JOBS} sheet in workbook')
    ws = workbook[SHEET_ALL_JOBS]
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []
    headers = [str(v) if v is not None else '' for v in rows[0]]
    records = []
    for raw in rows[1:]:
        row_map = {
            headers[idx]: ('' if idx >= len(raw) or raw[idx] is None else str(raw[idx]))
            for idx in range(len(headers))
            if headers[idx]
        }
        if not row_map.get('Job ID', '').strip():
            continue
        records.append(row_map)
    return records


def _style_sheet(ws, widths=None, editable_cols=()):
    ws.freeze_panes = 'C2'
    if ws.max_row >= 1 and ws.max_column >= 1:
        ws.auto_filter.ref = ws.dimensions
    for cell in ws[1]:
        cell.fill = PatternFill('solid', fgColor='203A55')
        cell.font = Font(color='FFFFFF', bold=True)
        cell.alignment = Alignment(wrap_text=True, vertical='center')
    ws.row_dimensions[1].height = 32
    for row in ws.iter_rows(min_row=2):
        ws.row_dimensions[row[0].row].height = 64
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical='top')
            if cell.column in editable_cols:
                cell.fill = PatternFill('solid', fgColor='FFF2CC')
    for col in range(1, ws.max_column + 1):
        ws.column_dimensions[ws.cell(1, col).column_letter].width = (widths or {}).get(col, 22)


def _replace_sheet(wb, name, values):
    if name in wb.sheetnames:
        del wb[name]
    ws = wb.create_sheet(name)
    for ri, row in enumerate(values, 1):
        for ci, value in enumerate(row, 1):
            text_cell(ws.cell(ri, ci), value)
    return ws


def _apply_url_links(ws, link_cols):
    for ri in range(2, ws.max_row + 1):
        for ci in link_cols:
            cell = ws.cell(ri, ci)
            val = cell.value
            if isinstance(val, str) and val.startswith(('https://', 'http://')):
                cell.hyperlink = val
                cell.font = Font(color='0563C1', underline='single')


def feedback_revision(output_dir):
    """Include both workbook edits and ledger edits in optimistic concurrency."""
    folder = Path(output_dir)
    wb_path = folder / DEFAULT_WORKBOOK_FILENAME
    ledger_path = folder / 'feedback.json'
    values = [digest(wb_path) if wb_path.exists() else '']
    values.append(digest(ledger_path) if ledger_path.exists() else '')
    return hashlib.sha256('|'.join(values).encode()).hexdigest()


def _build_derived_tables(all_records: list[dict[str, str]]):
    """Build Shortlist and Low_Match rows strictly from All_Jobs rows."""
    shortlist_rows = [SHORTLIST_HEADERS]
    shortlist_row_refs = []
    low_match_rows = [LOW_MATCH_HEADERS]
    low_match_row_refs = []

    for idx, rec in enumerate(all_records, start=2):
        if is_shortlisted_flag(rec.get('Shortlist')):
            shortlist_row_refs.append(idx)
            shortlist_rows.append([
                rec.get('Job ID', ''),
                rec.get('Công ty', ''),
                rec.get('Vị trí', ''),
                rec.get('Loại cơ hội', ''),
                rec.get('Địa điểm', ''),
                rec.get('Điểm phù hợp (%)', ''),
                rec.get('Lý do chọn / loại', ''),
                rec.get('Trạng thái tuyển', ''),
                rec.get('Hạn ứng tuyển', ''),
                rec.get('Phương thức nộp', ''),
                rec.get('Link ứng tuyển', ''),
                rec.get('Trạng thái hồ sơ', ''),
                rec.get('Số vòng Writer-Reviewer', ''),
                rec.get('Kết luận Reviewer', ''),
                rec.get('Thư mục hồ sơ', ''),
                rec.get('Quyết định của bạn', ''),
                rec.get('Ghi chú của bạn', ''),
                f'All_Jobs!A{idx}',
            ])
        if is_low_match_score(rec.get('Điểm phù hợp (%)')):
            low_match_row_refs.append(idx)
            low_match_rows.append([
                rec.get('Job ID', ''),
                rec.get('Công ty', ''),
                rec.get('Vị trí', ''),
                rec.get('Loại cơ hội', ''),
                rec.get('Địa điểm', ''),
                rec.get('Điểm phù hợp (%)', ''),
                rec.get('Lý do chọn / loại', ''),
                rec.get('Mức độ chưa chắc chắn', ''),
                rec.get('Trạng thái tuyển', ''),
                rec.get('Link nguồn', ''),
                f'All_Jobs!A{idx}',
            ])
    return shortlist_rows, shortlist_row_refs, low_match_rows, low_match_row_refs


def write_or_refresh_workbook(
    output_dir,
    jobs,
    *,
    today=None,
    feedback_patch=None,
    expected_revision=None,
    run_summary=None,
    sources=None,
    workbook_name=DEFAULT_WORKBOOK_FILENAME,
):
    """Create or atomically refresh Job_Review.xlsx with All_Jobs, Shortlist, Low_Match."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    lock = output_dir / '.review-refresh.lock'
    fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    os.close(fd)
    try:
        return _write_or_refresh(
            output_dir,
            jobs,
            today=today or date.today(),
            feedback_patch=feedback_patch,
            expected_revision=expected_revision,
            run_summary=run_summary,
            sources=sources,
            workbook_name=workbook_name,
        )
    finally:
        lock.unlink(missing_ok=True)


def _write_or_refresh(
    output_dir: Path,
    jobs,
    *,
    today: date,
    feedback_patch=None,
    expected_revision=None,
    run_summary=None,
    sources=None,
    workbook_name=DEFAULT_WORKBOOK_FILENAME,
):
    path = output_dir / workbook_name
    ledger_path = output_dir / 'feedback.json'
    existed = path.exists()
    original_hash = digest(path) if existed else None
    ledger_hash = digest(ledger_path) if ledger_path.exists() else None

    if feedback_patch is not None and (
        not expected_revision or feedback_revision(output_dir) != expected_revision
    ):
        raise ValueError('Feedback conflict: workbook changed; reload before saving')

    ledger = json.loads(ledger_path.read_text(encoding='utf-8')) if ledger_path.exists() else None
    incoming = {}
    if existed:
        wb = load_workbook(path)
        try:
            incoming = read_feedback(wb)
            if ledger and 'Review metadata' in wb.sheetnames:
                revision = wb['Review metadata']['B2'].value
                if revision != ledger.get('revision'):
                    raise ValueError('Workbook/feedback revision conflict; preserve both files and reconcile first')
        finally:
            wb.close()
        ledger = merge_feedback(ledger, incoming, original_hash)
    else:
        ledger = ledger or {'version': 1, 'records': {}, 'history': []}

    normalized = [normalize_job_record(job) for job in jobs]
    seen_ids = set()
    for rec in normalized:
        uid = rec['Job ID']
        if uid in seen_ids:
            raise ValueError('Duplicate Job ID in export input: ' + uid)
        seen_ids.add(uid)
        ledger['records'].setdefault(uid, {k: '' for k in FIELDS})

    if feedback_patch is not None:
        known_ids = seen_ids | set(incoming)
        for uid, fields in feedback_patch.items():
            if uid not in known_ids:
                raise ValueError('Unknown Job ID')
            if not fields or set(fields) - set(FIELDS):
                raise ValueError('Only user feedback fields can be changed')
            if any(not isinstance(value, str) or len(value) > 10000 for value in fields.values()):
                raise ValueError('Invalid feedback value')
            if 'decision' in fields and fields['decision'] not in DECISIONS:
                raise ValueError('Invalid decision')
            if 'application_status' in fields and fields['application_status'] not in STATUSES:
                raise ValueError('Invalid application status')
        ledger = merge_feedback(ledger, feedback_patch, original_hash, source='Local dashboard')

    for rec in normalized:
        fb = ledger['records'].get(rec['Job ID'], {})
        for header, field in USER_HEADER_TO_FIELD.items():
            if fb.get(field) is not None and fb.get(field) != '':
                rec[header] = fb[field]
            elif field in fb:
                rec[header] = fb[field]

    wb = Workbook()
    default_ws = wb.active
    wb.remove(default_ws)

    all_rows = [ALL_JOBS_HEADERS] + [
        [rec.get(h, '') for h in ALL_JOBS_HEADERS] for rec in normalized
    ]
    all_ws = _replace_sheet(wb, SHEET_ALL_JOBS, all_rows)
    _style_sheet(
        all_ws,
        widths={1: 18, 2: 26, 3: 34, 7: 24, 11: 42, 13: 32, 14: 34, 15: 34, 17: 34, 19: 34, 24: 28, 26: 32},
        editable_cols=set(USER_COL_INDICES),
    )
    _apply_url_links(
        all_ws,
        (ALL_JOBS_HEADERS.index('Link nguồn') + 1, ALL_JOBS_HEADERS.index('Link ứng tuyển') + 1),
    )

    if len(normalized) > 0:
        all_ws.data_validations.dataValidation = []
        dec_col = all_ws.cell(1, ALL_JOBS_HEADERS.index('Quyết định của bạn') + 1).column_letter
        stat_col = all_ws.cell(1, ALL_JOBS_HEADERS.index('Trạng thái ứng tuyển của bạn') + 1).column_letter
        for col, choices in [(dec_col, DECISIONS[1:]), (stat_col, STATUSES[1:])]:
            dv = DataValidation(type='list', formula1='"' + ','.join(choices) + '"', allow_blank=True)
            dv.showErrorMessage = True
            dv.error = 'Chọn trạng thái trong danh sách.'
            all_ws.add_data_validation(dv)
            dv.add(f'{col}2:{col}{all_ws.max_row}')

    shortlist_rows, shortlist_refs, low_match_rows, low_match_refs = _build_derived_tables(normalized)

    short_ws = _replace_sheet(wb, SHEET_SHORTLIST, shortlist_rows)
    _style_sheet(short_ws, widths={1: 18, 2: 26, 3: 34, 7: 42, 11: 34, 15: 28, 17: 32, 18: 18})
    _apply_url_links(short_ws, (SHORTLIST_HEADERS.index('Link ứng tuyển') + 1,))
    ref_col_short = SHORTLIST_HEADERS.index('Mở dòng All_Jobs') + 1
    for ri, all_row_idx in enumerate(shortlist_refs, start=2):
        short_ws.cell(ri, ref_col_short).hyperlink = f"#'{SHEET_ALL_JOBS}'!A{all_row_idx}"
        short_ws.cell(ri, ref_col_short).font = Font(color='0563C1', underline='single')
    short_ws.protection.sheet = True
    short_ws.protection.autoFilter = False

    low_ws = _replace_sheet(wb, SHEET_LOW_MATCH, low_match_rows)
    _style_sheet(low_ws, widths={1: 18, 2: 26, 3: 34, 7: 42, 8: 26, 10: 34, 11: 18})
    _apply_url_links(low_ws, (LOW_MATCH_HEADERS.index('Link nguồn') + 1,))
    ref_col_low = LOW_MATCH_HEADERS.index('Mở dòng All_Jobs') + 1
    for ri, all_row_idx in enumerate(low_match_refs, start=2):
        low_ws.cell(ri, ref_col_low).hyperlink = f"#'{SHEET_ALL_JOBS}'!A{all_row_idx}"
        low_ws.cell(ri, ref_col_low).font = Font(color='0563C1', underline='single')
    low_ws.protection.sheet = True
    low_ws.protection.autoFilter = False

    if sources is not None:
        source_rows = [SOURCES_HEADERS]
        for src in sources:
            http_counts = src.get('http_status_counts') or {}
            http_summary = (
                ', '.join(f'{k}:{v}' for k, v in sorted(http_counts.items()))
                if isinstance(http_counts, dict) and http_counts
                else str(src.get('http_status') or '')
            )
            status_val = str(src.get('status') or '').strip()
            if not status_val:
                if int(src.get('fetched', 0) or 0) > 0:
                    status_val = 'active'
                elif isinstance(http_counts, dict) and any(str(k) in {'401', '403', '429'} for k in http_counts):
                    status_val = 'blocked'
                else:
                    status_val = 'checked'
            source_rows.append([
                src.get('source_id', ''),
                src.get('name', '') or src.get('source_id', ''),
                src.get('country', '') or src.get('region', ''),
                src.get('connector_type', ''),
                src.get('role_scope', ''),
                src.get('url', ''),
                status_val,
                src.get('fetched', 0),
                src.get('accepted_new', 0),
                src.get('pages_visited', 0),
                http_summary,
                src.get('reason', ''),
            ])
        src_ws = _replace_sheet(wb, SHEET_SOURCES, source_rows)
        _style_sheet(src_ws, widths={1: 24, 2: 32, 3: 20, 4: 12, 5: 18, 6: 46, 7: 14, 11: 18, 12: 28})
        _apply_url_links(src_ws, (SOURCES_HEADERS.index('URL') + 1,))
        src_ws.protection.sheet = True
        src_ws.protection.autoFilter = False

    revision = hashlib.sha256(json_text(ledger['records']).encode('utf-8')).hexdigest()
    ledger['revision'] = revision
    meta = _replace_sheet(wb, 'Review metadata', [['Key', 'Value'], ['feedback_revision', revision]])
    meta.sheet_state = 'hidden'

    wb.active = 0  # All_Jobs

    report = {
        'as_of': today.isoformat(),
        'total_jobs': len(normalized),
        'shortlist_count': len(shortlist_refs),
        'low_match_count': len(low_match_refs),
        'closed_count': sum(
            str(r.get('Trạng thái tuyển', '')).strip().casefold() in {'đã đóng', 'da dong', 'closed'}
            for r in normalized
        ),
        'api_completion_calls': (run_summary or {}).get('api_completion_calls', 0),
        'previous_workbook_sha256': original_hash,
    }
    if run_summary:
        report.update({k: v for k, v in run_summary.items() if k not in report})

    with tempfile.TemporaryDirectory(dir=output_dir, prefix='.review-') as temp_dir:
        temp = Path(temp_dir)
        staged = temp / path.name
        wb.save(staged)
        wb.close()

        check = load_workbook(staged)
        try:
            expected_fb = {
                uid: {k: ledger['records'][uid].get(k, '') for k in FIELDS}
                for uid in seen_ids
            }
            if read_feedback(check) != expected_fb:
                raise ValueError('Workbook feedback verification mismatch')
        finally:
            check.close()

        report['workbook_sha256'] = digest(staged)
        for fname, data in [('feedback.json', ledger), ('run_report.json', report)]:
            (temp / fname).write_text(json_text(data), encoding='utf-8')

        if existed and digest(path) != original_hash:
            raise RuntimeError('Workbook changed during export; no files replaced')
        if (digest(ledger_path) if ledger_path.exists() else None) != ledger_hash:
            raise RuntimeError('Feedback ledger changed during export; no files replaced')

        backups = output_dir / 'backups'
        backups.mkdir(exist_ok=True)
        if existed and original_hash:
            backup = backups / f'Job_Review-{original_hash}.xlsx'
            if not backup.exists():
                shutil.copy2(path, backup)
        if ledger_path.exists() and ledger_hash:
            ledger_backup = backups / f'feedback-{ledger_hash}.json'
            if not ledger_backup.exists():
                shutil.copy2(ledger_path, ledger_backup)

        os.replace(staged, path)
        for fname in ('feedback.json', 'run_report.json'):
            os.replace(temp / fname, output_dir / fname)

    return report


def update_user_feedback(
    output_dir,
    uid: str,
    fields: dict[str, str],
    expected_revision: str,
    *,
    today=None,
    workbook_name=DEFAULT_WORKBOOK_FILENAME,
):
    """Update one job's user feedback directly in All_Jobs and refresh Shortlist/Low_Match."""
    output_dir = Path(output_dir)
    wb_path = output_dir / workbook_name
    if not wb_path.exists():
        raise FileNotFoundError(f'Missing workbook: {wb_path}')
    wb = load_workbook(wb_path, read_only=True)
    try:
        rows = read_all_jobs_rows(wb)
    finally:
        wb.close()
    return write_or_refresh_workbook(
        output_dir,
        rows,
        today=today,
        feedback_patch={uid: fields},
        expected_revision=expected_revision,
        workbook_name=workbook_name,
    )

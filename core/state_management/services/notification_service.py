"""
判定通知服務（Email）

定期檢查新錄音的「CPC016_Gan 移動門檻」與「kNN」判定，任一觸發或由運轉轉為停機時寄送 Email，
內容列出兩者的判定、分數與門檻。判定來源與網頁相同（views.model_compare_views._load_rows），不需開啟網頁。

- 每筆錄音僅評估一次：移動門檻與 kNN 皆有結果，或錄音後超過 RESULT_WAIT 仍缺其一時評估；結果寫入 notification_log。
- 停機僅於由運轉轉為停機的第一筆通知，持續停機不重複通知。
- 移動門檻 abnormal、normal + insufficient data 與 kNN abnormal 僅於連續出現的第一筆通知；
  出現其他判定（如回到 normal）後再次出現時重新通知。
- 「停機前一筆」警告須待下一筆錄音才補標，該筆屆時已評估，不另行通知；部分停機警告為即時判定，會觸發通知。
- 首次啟動（notification_log 無資料）時將既有錄音全數記為已評估，不寄送歷史通知。
- 錄音時間早於 MAX_AGE 者（如補匯入的舊資料）僅記錄、不通知。
"""
import logging
import re
import smtplib
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from html import escape
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

LOG_COLLECTION = 'notification_log'
RESULT_WAIT = timedelta(hours=2)
MAX_AGE = timedelta(hours=24)
MAX_ATTEMPTS = 3
TAIPEI = timezone(timedelta(hours=8))

# 連續出現時僅通知第一筆的判定
TREND_EDGE_ONLY = {'abnormal', 'normal_insufficient'}
KNN_EDGE_ONLY = {'abnormal'}

TREND_LABELS = {
    'abnormal': 'abnormal',
    'warning': 'warning',
    'insufficient': 'insufficient data',
    'normal_insufficient': 'normal + insufficient data',
    'normal': 'normal',
    'stopped': 'stopped',
}
STATE_LABELS = {'running': 'running', 'stopped': 'stopped', 'partial': 'warning（部分停機）'}
_DEVICE = re.compile(r'^(.+?)_\d{8}_\d{6}')


def trend_category(res: Optional[Dict[str, Any]]) -> Optional[str]:
    """移動門檻判定類別；normal 但加註資料不足者為 normal_insufficient"""
    if not res:
        return None
    pred = res.get('prediction')
    if pred == 'watch':
        return 'abnormal'
    if pred == 'normal' and (res.get('details') or {}).get('note') == 'insufficient data':
        return 'normal_insufficient'
    return pred


def is_stopped(results: Dict[str, Dict[str, Any]]) -> Optional[bool]:
    """運轉狀態；依運轉狀態欄，無則依 kNN 判定，皆無時回傳 None"""
    for key in ('state', 'knn'):
        pred = (results.get(key) or {}).get('prediction')
        if pred not in (None, 'unknown'):
            return pred == 'stopped'
    return None


def evaluate(rows: Iterable[Dict[str, Any]], processed: Set[str], now: datetime,
             trend_triggers: Set[str], knn_triggers: Set[str]) -> List[Tuple[Dict[str, Any], List[str]]]:
    """
    評估尚未處理的錄音

    Args:
        rows: _load_rows 輸出（含 analyze_uuid、time〔UTC，naive〕、results）
        processed: 已評估的 analyze_uuid
        now: 目前時間（UTC，naive）
        trend_triggers: 觸發通知的移動門檻類別
        knn_triggers: 觸發通知的 kNN 判定

    Returns:
        [(錄音, 觸發原因)]，依錄音時間排序；觸發原因為空者僅記錄、不通知
    """
    seq = sorted((r for r in rows if r.get('time') and r.get('analyze_uuid')), key=lambda r: r['time'])
    out = []
    prev_stopped: Optional[bool] = None
    prev_trend: Optional[str] = None
    prev_knn: Optional[str] = None
    for r in seq:
        res = r['results']
        stopped = is_stopped(res)
        if r['analyze_uuid'] not in processed:
            ready = 'knn' in res and 'trend' in res
            trend = trend_category(res.get('trend'))
            if ready or now - r['time'] >= RESULT_WAIT:
                reasons = []
                if now - r['time'] <= MAX_AGE:
                    if stopped and prev_stopped is False:
                        reasons.append('停機')
                    if trend in trend_triggers and not (trend in TREND_EDGE_ONLY and trend == prev_trend):
                        reasons.append(f'移動門檻 {TREND_LABELS.get(trend, trend)}')
                    knn = (res.get('knn') or {}).get('prediction')
                    if knn in knn_triggers and not (knn in KNN_EDGE_ONLY and knn == prev_knn):
                        reasons.append(f'kNN {knn}')
                out.append((r, reasons))
        if stopped is not None:
            prev_stopped = stopped
        if 'trend' in res:
            prev_trend = trend_category(res['trend'])
        if 'knn' in res:
            prev_knn = res['knn'].get('prediction')
    return out


def _fmt(value: Any, digits: int = 3) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f'{value:.{digits}f}'
    return '—'


def _trend_note(res: Dict[str, Any]) -> str:
    d = res.get('details') or {}
    notes = []
    if d.get('window_count') is not None:
        notes.append(f"最近 12 小時 {d.get('below_count', 0)}/{d['window_count']} 筆低於門檻")
    if res.get('reason'):
        notes.append(res['reason'])
    if d.get('mismatch_reason'):
        notes.append(f"基準不代表目前聲音（{d['mismatch_reason']}）")
    if d.get('warning_source'):
        notes.append(f"警告來源：{d['warning_source']}")
    return '；'.join(notes)


def _knn_note(res: Dict[str, Any]) -> str:
    d = res.get('details') or {}
    notes = []
    if d.get('comb_strength') is not None:
        notes.append(f"梳強度 {_fmt(d['comb_strength'], 1)}（運轉門檻 {_fmt(d.get('running_threshold'), 0)}）")
    if d.get('rms_dbfs') is not None:
        notes.append(f"收音位準 {_fmt(d['rms_dbfs'], 1)} dBFS")
    if res.get('reason'):
        notes.append(res['reason'])
    return '；'.join(notes)


def _state_note(res: Dict[str, Any]) -> str:
    d = res.get('details') or {}
    if d.get('level_change_db') is not None:
        return f"位準變化 {d['level_change_db']} dB，{d.get('order_drop_count', 0)} 個階次下降 ≥10 dB"
    return res.get('reason') or ''


def build_message(row: Dict[str, Any], reasons: List[str], base_url: str) -> Tuple[str, str, str]:
    """
    組成通知內容

    Returns:
        (主旨, 純文字內容, HTML 內容)
    """
    res = row['results']
    t = row['time'].replace(tzinfo=timezone.utc).astimezone(TAIPEI)
    match = _DEVICE.match(row.get('filename') or '')
    device = match.group(1) if match else '設備'
    subject = f"[{device}] {'、'.join(reasons)}（{t:%m/%d %H:%M}）"

    trend = res.get('trend') or {}
    knn = res.get('knn') or {}
    state = res.get('state') or {}
    table = [
        ('CPC016_Gan 移動門檻', TREND_LABELS.get(trend_category(trend), trend.get('prediction') or '—'),
         _fmt(trend.get('score')), _fmt(trend.get('threshold')), '正常機率中位數，低於門檻為異常方向；' + _trend_note(trend)),
        ('kNN', knn.get('prediction') or '—', _fmt(knn.get('score')), _fmt(knn.get('threshold')),
         '分數高於門檻為異常；' + _knn_note(knn)),
        ('運轉狀態', STATE_LABELS.get(state.get('prediction'), state.get('prediction') or '—'), '—', '—', _state_note(state)),
    ]
    link = f"{base_url.rstrip('/')}/data/{row['analyze_uuid']}" if base_url else ''

    lines = [f'設備：{device}', f'錄音時間：{t:%Y-%m-%d %H:%M:%S}（台灣時間）', f"檔名：{row.get('filename') or '—'}",
             f"觸發：{'、'.join(reasons)}", '']
    for name, pred, score, thr, note in table:
        lines.append(f'{name}：{pred}｜分數 {score}｜門檻 {thr}' + (f'｜{note.rstrip("；")}' if note.strip('；') else ''))
    if link:
        lines += ['', f'錄音詳情：{link}']
    text = '\n'.join(lines)

    cells = ''.join(
        f'<tr><td>{escape(n)}</td><td><b>{escape(p)}</b></td><td>{s}</td><td>{h}</td>'
        f'<td>{escape(note.rstrip("；"))}</td></tr>' for n, p, s, h, note in table)
    html = (
        f'<p>設備：{escape(device)}<br>錄音時間：{t:%Y-%m-%d %H:%M:%S}（台灣時間）<br>'
        f"檔名：{escape(row.get('filename') or '—')}<br>觸發：<b>{escape('、'.join(reasons))}</b></p>"
        '<table border="1" cellpadding="6" cellspacing="0" style="border-collapse:collapse">'
        '<tr><th>欄位</th><th>判定</th><th>分數</th><th>門檻</th><th>說明</th></tr>'
        f'{cells}</table>'
        + (f'<p><a href="{escape(link)}">錄音詳情</a></p>' if link else '')
    )
    return subject, text, html


def send_email(cfg, subject: str, text: str, html: str) -> None:
    """以 SMTP 寄送；失敗時拋出例外"""
    recipients = [a.strip() for a in cfg.NOTIFY_EMAIL_TO.split(',') if a.strip()]
    if not cfg.SMTP_HOST or not recipients:
        raise RuntimeError('未設定 SMTP_HOST 或 NOTIFY_EMAIL_TO')
    msg = EmailMessage()
    msg['Subject'] = subject
    msg['From'] = cfg.SMTP_FROM or cfg.SMTP_USER
    msg['To'] = ', '.join(recipients)
    msg.set_content(text)
    msg.add_alternative(html, subtype='html')
    smtp_cls = smtplib.SMTP_SSL if cfg.SMTP_USE_SSL else smtplib.SMTP
    with smtp_cls(cfg.SMTP_HOST, cfg.SMTP_PORT, timeout=30) as server:
        if not cfg.SMTP_USE_SSL:
            server.starttls()
        if cfg.SMTP_USER:
            server.login(cfg.SMTP_USER, cfg.SMTP_PASSWORD)
        server.send_message(msg)


def _split(value: str) -> Set[str]:
    return {v.strip() for v in (value or '').split(',') if v.strip()}


class NotificationService:
    """判定通知排程"""

    def __init__(self):
        self.scheduler = None
        self._index_ready = False

    def start(self) -> None:
        from apscheduler.schedulers.background import BackgroundScheduler
        from config import get_config
        cfg = get_config()
        if not cfg.NOTIFY_ENABLED:
            logger.info('判定通知未啟用（NOTIFY_ENABLED=false）')
            return
        self.scheduler = BackgroundScheduler(daemon=True, job_defaults={'coalesce': True, 'max_instances': 1})
        self.scheduler.add_job(self.run_once, 'interval', seconds=cfg.NOTIFY_INTERVAL_SECONDS,
                               id='judgement_notification', next_run_time=datetime.now())
        self.scheduler.start()
        logger.info(f'判定通知已啟動：每 {cfg.NOTIFY_INTERVAL_SECONDS} 秒檢查，'
                    f"{'僅寫日誌' if cfg.NOTIFY_DRY_RUN else '寄送 Email'}")

    def run_once(self, now: Optional[datetime] = None) -> Dict[str, int]:
        """執行一次檢查；回傳各狀態筆數"""
        from config import get_config
        from utils.mongodb_handler import get_db
        from views.model_compare_views import _load_rows
        cfg = get_config()
        db = get_db()
        log = db[LOG_COLLECTION]
        if not self._index_ready:
            log.create_index('analyze_uuid', unique=True)
            self._index_ready = True
        now = now or datetime.now(timezone.utc).replace(tzinfo=None)
        try:
            rows = _load_rows(db[cfg.COLLECTIONS['recordings']])
        except Exception as exc:
            logger.error(f'判定通知：載入錄音失敗：{exc}', exc_info=True)
            return {}
        return self.process(rows, log, cfg, now)

    def process(self, rows: List[Dict[str, Any]], log, cfg, now: datetime) -> Dict[str, int]:
        from pymongo.errors import DuplicateKeyError
        counts = {'baseline': 0, 'no_trigger': 0, 'sent': 0, 'dry_run': 0, 'failed': 0}
        if log.estimated_document_count() == 0:
            docs = [{'analyze_uuid': r['analyze_uuid'], 'status': 'baseline', 'evaluated_at': now}
                    for r in rows if r.get('analyze_uuid')]
            if docs:
                log.insert_many(docs, ordered=False)
            counts['baseline'] = len(docs)
            logger.info(f'判定通知：首次啟動，既有 {len(docs)} 筆記為已評估')
            return counts

        processed = {d['analyze_uuid'] for d in log.find({}, {'analyze_uuid': 1})}
        pending = []
        for row, reasons in evaluate(rows, processed, now, _split(cfg.NOTIFY_TREND_TRIGGERS), _split(cfg.NOTIFY_KNN_TRIGGERS)):
            doc = {'analyze_uuid': row['analyze_uuid'], 'recording_time': row['time'], 'evaluated_at': now,
                   'reasons': reasons, 'status': 'pending' if reasons else 'no_trigger', 'attempts': 0}
            try:
                log.insert_one(doc)
            except DuplicateKeyError:
                continue
            if reasons:
                pending.append((row, reasons))
            else:
                counts['no_trigger'] += 1

        by_uuid = {r['analyze_uuid']: r for r in rows}
        for doc in log.find({'status': 'failed', 'attempts': {'$lt': MAX_ATTEMPTS}}):
            row = by_uuid.get(doc['analyze_uuid'])
            if row:
                pending.append((row, doc.get('reasons') or []))

        for row, reasons in pending:
            subject, text, html = build_message(row, reasons, cfg.PUBLIC_BASE_URL)
            if cfg.NOTIFY_DRY_RUN:
                logger.info(f'判定通知（僅寫日誌）：{subject}\n{text}')
                log.update_one({'analyze_uuid': row['analyze_uuid']}, {'$set': {'status': 'dry_run', 'subject': subject}})
                counts['dry_run'] += 1
                continue
            try:
                send_email(cfg, subject, text, html)
                log.update_one({'analyze_uuid': row['analyze_uuid']},
                               {'$set': {'status': 'sent', 'subject': subject, 'sent_at': now}, '$inc': {'attempts': 1}})
                counts['sent'] += 1
                logger.info(f'判定通知已寄送：{subject}')
            except Exception as exc:
                log.update_one({'analyze_uuid': row['analyze_uuid']},
                               {'$set': {'status': 'failed', 'subject': subject, 'error': str(exc)}, '$inc': {'attempts': 1}})
                counts['failed'] += 1
                logger.error(f'判定通知寄送失敗：{subject}：{exc}')
        return counts


notification_service = NotificationService()

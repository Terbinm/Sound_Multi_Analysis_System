"""
資料列表與詳情視圖
提供錄音資料的篩選、查看與分析結果展示
"""
import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Tuple, Optional

from flask import render_template, request, abort
from flask_login import login_required

from views import views_bp
from utils.mongodb_handler import get_db
from config import get_config
from models.routing_rule import RoutingRule
from models.analysis_config import AnalysisConfig
from views.model_compare_views import MODEL_GROUPS, PREDICTION_LABELS, build_model_results, get_derived_map

logger = logging.getLogger(__name__)


def _build_name_mappings(records: List[Dict[str, Any]]) -> Dict[str, Dict[str, str]]:
    """
    從記錄中收集 router_id 和 config_id，建立名稱映射表

    Returns:
        {
            'routers': {router_id: rule_name, ...},
            'configs': {config_id: config_name, ...}
        }
    """
    router_ids = set()
    config_ids = set()

    # 收集所有 ID
    for rec in records:
        latest = rec.get('latest_run')
        if latest:
            if latest.get('router_id'):
                router_ids.add(latest['router_id'])
            if latest.get('analysis_config_id'):
                config_ids.add(latest['analysis_config_id'])

    # 建立 router_id -> rule_name 映射
    router_names = {}
    for rid in router_ids:
        rule = RoutingRule.get_by_router_id(rid)
        if rule:
            router_names[rid] = rule.rule_name
        else:
            router_names[rid] = rid[:8] + '...'  # 截斷顯示

    # 建立 config_id -> config_name 映射
    config_names = {}
    for cid in config_ids:
        config = AnalysisConfig.get_by_id(cid)
        if config:
            config_names[cid] = config.config_name
        else:
            config_names[cid] = cid[:8] + '...'  # 截斷顯示

    return {
        'routers': router_names,
        'configs': config_names
    }


def _normalize_steps(step_payload: Any) -> List[Dict[str, Any]]:
    """將 steps 轉為可排序的列表，保持動態欄位"""
    if isinstance(step_payload, dict):
        steps = [
            {'name': name, **(content or {})}
            for name, content in step_payload.items()
        ]
        return sorted(steps, key=lambda s: s.get('display_order', 999))
    if isinstance(step_payload, list):
        return step_payload
    return []


def _normalize_runs(record: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """
    解析 analyze_features.runs 結構，支援 dict/list 與舊版格式
    Returns: (runs, latest_run)
    """
    analyze_features = record.get('analyze_features', {}) or {}
    runs_container = analyze_features.get('runs') if isinstance(analyze_features, dict) else None

    raw_runs: List[Dict[str, Any]] = []
    if isinstance(runs_container, dict):
        raw_runs = list(runs_container.values())
    elif isinstance(runs_container, list):
        raw_runs = runs_container
    elif isinstance(analyze_features, list):
        # legacy: treat top-level list as single run
        raw_runs = [{
            'analysis_id': f"legacy-{record.get('AnalyzeUUID', 'unknown')}",
            'steps': analyze_features,
            'analysis_summary': record.get('analysis_summary', {}),
            'requested_at': record.get('created_at'),
            'started_at': record.get('processing_started_at'),
            'completed_at': record.get('updated_at'),
            'error_message': record.get('error_message')
        }]

    runs: List[Dict[str, Any]] = []
    for idx, run in enumerate(raw_runs, start=1):
        context = run.get('analysis_context', {}) or {}
        routing_ctx = context.get('routing_rule', {}) if isinstance(context, dict) else {}
        config_ctx = context.get('analysis_config', {}) if isinstance(context, dict) else {}
        node_ctx = context.get('node', {}) if isinstance(context, dict) else {}

        analysis_summary = run.get('analysis_summary', {}) or {}
        steps = _normalize_steps(run.get('steps'))

        status = 'completed'
        if run.get('error_message'):
            status = 'failed'
        elif not run.get('completed_at'):
            status = 'processing'

        runs.append({
            'index': idx,
            'analysis_id': run.get('analysis_id'),
            'analysis_summary': analysis_summary,
            'analysis_config_id': run.get('analysis_config_id') or config_ctx.get('config_id'),
            'analysis_method_id': run.get('analysis_method_id') or config_ctx.get('analysis_method_id'),
            'routing_rule_id': run.get('routing_rule_id') or routing_ctx.get('rule_id'),
            'router_id': run.get('router_id') or routing_ctx.get('router_id'),
            'node_id': run.get('node_id') or node_ctx.get('node_id'),
            'analysis_context': context,
            'steps': steps,
            'requested_at': run.get('requested_at'),
            'started_at': run.get('started_at'),
            'completed_at': run.get('completed_at'),
            'error_message': run.get('error_message'),
            'status': status
        })

    runs = sorted(
        runs,
        key=lambda r: r.get('started_at') or r.get('requested_at') or datetime.min
    )
    for i, run in enumerate(runs, start=1):
        run['index'] = i

    latest_run = None
    latest_id = analyze_features.get('latest_analysis_id') if isinstance(analyze_features, dict) else None
    if latest_id:
        latest_run = next((r for r in runs if r.get('analysis_id') == latest_id), None)
    if not latest_run and runs:
        # fallback: 使用完成時間排序
        latest_run = sorted(
            runs,
            key=lambda r: r.get('completed_at') or r.get('started_at') or datetime.min,
            reverse=True
        )[0]

    return runs, latest_run


# 篩選欄位對應執行紀錄（analyze_features.runs）中的欄位
_RUN_FIELD_FILTERS = {
    'router_id': 'router_id',
    'rule_id': 'routing_rule_id',
    'config_id': 'analysis_config_id',
    'analysis_method_id': 'analysis_method_id',
}


def _run_status_condition(status: str) -> Optional[Dict[str, Any]]:
    """執行紀錄狀態條件，與列表狀態欄（_normalize_runs）的判定一致"""
    err = {'$ifNull': ['$$this.v.error_message', '']}
    has_error = {'$ne': [err, '']}
    done = {'$ne': [{'$ifNull': ['$$this.v.completed_at', None]}, None]}
    started = {'$ne': [{'$ifNull': ['$$this.v.started_at', None]}, None]}
    return {
        'failed': has_error,
        'completed': {'$and': [{'$not': [has_error]}, done]},
        'processing': {'$and': [{'$not': [has_error]}, {'$not': [done]}, started]},
        'pending': {'$and': [{'$not': [has_error]}, {'$not': [done]}, {'$not': [started]}]},
    }.get(status)


def _build_run_filter(args: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    以錄音的執行紀錄篩選：同一筆執行紀錄須同時符合所有條件。
    直接讀取執行紀錄，正式機匯入、本機無任務紀錄的執行也能篩選。
    """
    conds = []
    for key, field in _RUN_FIELD_FILTERS.items():
        value = args.get(key, '').strip()
        if value:
            conds.append({'$eq': ['$$this.v.' + field, value]})
    status = args.get('status', '').strip()
    if status:
        cond = _run_status_condition(status)
        if cond is not None:
            conds.append(cond)
    if not conds:
        return None
    return {'$expr': {'$gt': [{'$size': {'$filter': {
        'input': {'$objectToArray': {'$ifNull': ['$analyze_features.runs', {}]}},
        'cond': {'$and': conds} if len(conds) > 1 else conds[0],
    }}}, 0]}}


@views_bp.route('/data')
@login_required
def data_list():
    """資料列表與篩選"""
    try:
        config = get_config()
        db = get_db()
        recordings_col = db[config.COLLECTIONS['recordings']]
        # === 查詢篩選選項 ===
        filter_options = {
            'dataset_uuids': sorted([u for u in recordings_col.distinct('info_features.dataset_UUID') if u]),
            'routers': [],
            'rules': [],
            'configs': [],
            'methods': []
        }

        # 從 RoutingRule 獲取 router 和 rule 選項
        all_rules = RoutingRule.get_all(enabled_only=False)
        for rule in all_rules:
            filter_options['rules'].append({
                'id': rule.rule_id,
                'name': rule.rule_name
            })
            for rid in rule.router_ids:
                filter_options['routers'].append({
                    'id': rid,
                    'name': rule.rule_name
                })

        # 從 AnalysisConfig 獲取 config 和 method 選項
        all_configs = AnalysisConfig.get_all(enabled_only=False, limit=None)
        method_set = set()
        for cfg in all_configs:
            filter_options['configs'].append({
                'id': cfg.config_id,
                'name': cfg.config_name
            })
            if cfg.analysis_method_id:
                method_set.add(cfg.analysis_method_id)
        # 正式機匯入的執行紀錄所用配置與方法不在本機配置中，另行列入
        known_configs = {c['id'] for c in filter_options['configs']}
        run_meta = recordings_col.aggregate([
            {'$project': {'r': {'$objectToArray': {'$ifNull': ['$analyze_features.runs', {}]}}}},
            {'$unwind': '$r'},
            {'$group': {'_id': None, 'configs': {'$addToSet': '$r.v.analysis_config_id'},
                        'methods': {'$addToSet': '$r.v.analysis_method_id'}}},
        ])
        run_meta = next(run_meta, {}) or {}
        for cid in sorted(c for c in run_meta.get('configs', []) if c and c not in known_configs):
            filter_options['configs'].append({'id': cid, 'name': f'正式機匯入（{cid[:8]}）'})
        method_set.update(m for m in run_meta.get('methods', []) if m)
        filter_options['methods'] = sorted(method_set)

        # 解析查詢參數
        page = max(request.args.get('page', 1, type=int), 1)
        page_size = request.args.get('page_size', 20, type=int)
        page_size = max(1, min(page_size, 100))
        skip = (page - 1) * page_size

        keyword = request.args.get('q', '').strip()
        dataset_uuid = request.args.get('dataset_uuid', '').strip()

        base_query: Dict[str, Any] = {}
        # 關鍵字與 Dataset 以字面比對，跳脫正規表達式特殊字元
        if keyword:
            pattern = re.escape(keyword)
            base_query['$or'] = [
                {'AnalyzeUUID': {'$regex': pattern, '$options': 'i'}},
                {'files.raw.filename': {'$regex': pattern, '$options': 'i'}}
            ]
        if dataset_uuid:
            base_query['info_features.dataset_UUID'] = {'$regex': f"^{re.escape(dataset_uuid)}$", '$options': 'i'}

        run_filter = _build_run_filter(request.args)
        if run_filter:
            base_query.update(run_filter)

        total = recordings_col.count_documents(base_query)
        # 頁碼超出範圍時顯示最後一頁
        page = min(page, max((total + page_size - 1) // page_size, 1))
        skip = (page - 1) * page_size
        cursor = recordings_col.find(base_query).sort('created_at', -1).skip(skip).limit(page_size)

        derived_map = get_derived_map(recordings_col)
        records = []
        for doc in cursor:
            runs, latest_run = _normalize_runs(doc)
            latest_summary = (latest_run or {}).get('analysis_summary', {}) or {}
            records.append({
                'analyze_uuid': doc.get('AnalyzeUUID'),
                'filename': doc.get('files', {}).get('raw', {}).get('filename'),
                'dataset_uuid': doc.get('info_features', {}).get('dataset_UUID'),
                'upload_time': doc.get('info_features', {}).get('upload_time') or doc.get('created_at'),
                'runs': runs,
                'latest_run': latest_run,
                'latest_prediction': latest_summary.get('final_prediction'),
                'latest_summary': latest_summary,
                'model_results': {**build_model_results(runs), **derived_map.get(doc.get('AnalyzeUUID'), {})}
            })

        pagination = {
            'page': page,
            'page_size': page_size,
            'total': total,
            'pages': (total + page_size - 1) // page_size
        }

        # 建立名稱映射表
        name_mappings = _build_name_mappings(records)

        return render_template(
            'data/list.html',
            records=records,
            pagination=pagination,
            router_names=name_mappings['routers'],
            config_names=name_mappings['configs'],
            filter_options=filter_options,
            model_groups=MODEL_GROUPS,
            prediction_labels=PREDICTION_LABELS
        )

    except Exception as exc:
        logger.error(f"載入資料列表失敗: {exc}", exc_info=True)
        return render_template(
            'data/list.html',
            records=[],
            pagination={'page': 1, 'page_size': 20, 'total': 0, 'pages': 0},
            router_names={},
            config_names={},
            filter_options={'dataset_uuids': [], 'routers': [], 'rules': [], 'configs': [], 'methods': []},
            error=str(exc)
        )


@views_bp.route('/data/<analyze_uuid>')
@login_required
def data_detail(analyze_uuid: str):
    """單筆資料詳情頁"""
    try:
        config = get_config()
        db = get_db()
        recordings_col = db[config.COLLECTIONS['recordings']]
        logs_col = db[config.COLLECTIONS['task_execution_logs']]

        record = recordings_col.find_one({'AnalyzeUUID': analyze_uuid})
        if not record:
            abort(404)

        runs, latest_run = _normalize_runs(record)
        logs = list(
            logs_col.find({'analyze_uuid': analyze_uuid}).sort('created_at', -1).limit(200)
        )

        return render_template(
            'data/detail.html',
            record=record,
            runs=runs,
            latest_run=latest_run,
            logs=logs,
            model_results={**build_model_results(runs), **get_derived_map(recordings_col).get(analyze_uuid, {})},
            model_groups=MODEL_GROUPS,
            prediction_labels=PREDICTION_LABELS
        )

    except Exception as exc:
        logger.error(f"載入資料詳情失敗: {exc}", exc_info=True)
        abort(500)


@views_bp.route('/data/<analyze_uuid>/run/<analysis_id>')
@login_required
def run_detail(analyze_uuid: str, analysis_id: str):
    """Run 詳情頁 - 顯示單一分析執行的詳細資訊"""
    try:
        config = get_config()
        db = get_db()
        recordings_col = db[config.COLLECTIONS['recordings']]

        record = recordings_col.find_one({'AnalyzeUUID': analyze_uuid})
        if not record:
            abort(404)

        runs, _ = _normalize_runs(record)

        # Find the specific run
        run = next((r for r in runs if r.get('analysis_id') == analysis_id), None)
        if not run:
            abort(404)

        # Get name mappings for display
        router_name = None
        config_name = None
        rule_name = None

        if run.get('router_id'):
            rule = RoutingRule.get_by_router_id(run['router_id'])
            if rule:
                router_name = rule.rule_name
                rule_name = rule.rule_name

        if run.get('analysis_config_id'):
            analysis_config = AnalysisConfig.get_by_id(run['analysis_config_id'])
            if analysis_config:
                config_name = analysis_config.config_name

        return render_template(
            'data/run_detail.html',
            record=record,
            run=run,
            runs=runs,
            router_name=router_name,
            config_name=config_name,
            rule_name=rule_name
        )

    except Exception as exc:
        logger.error(f"載入 Run 詳情失敗: {exc}", exc_info=True)
        if '404' in str(exc):
            abort(404)
        abort(500)

"""実行履歴から，未確認のGAS候補名だけを集める．

Apps Script API の ``processes.list``（本人の最近の実行履歴）をページングし，
``projectName`` ごとに件数をまとめる．ID・親・実行関数名・時刻などの他の情報は
推定も保持もしない．結果は ``candidates``／``truncated``／``status`` だけを持つ．
例外は呼び出し元へ伝播させず，status で失敗・部分成功を示す．
"""
__all__ = ["collect_candidates"]

_PROCESSES_URL = "https://script.googleapis.com/v1/processes"
_FIELDS = "nextPageToken,processes(projectName)"


def _result(counts, truncated, status):
    candidates = [
        {"name": name, "count": count}
        for name, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ]
    return {"candidates": candidates, "truncated": truncated, "status": status}


def _failed(counts, fetched):
    """失敗・不正応答時の結果．1ページでも正常に読めていれば部分成功とする．"""
    if fetched:
        return _result(counts, True, "partial")
    return {"candidates": [], "truncated": False, "status": "failed"}


def _valid_page(raw):
    """応答を (processes，nextPageToken) に落とす．不正ならNoneを返す．

    processes が欠けた応答は空のページとして扱う（APIが空を省略するため）．
    nextPageToken が文字列でないページは，そのページごと捨てる．
    """
    if not isinstance(raw, dict) or raw.get("error") is not None:
        return None
    processes = raw.get("processes", [])
    if not isinstance(processes, list):
        return None
    token = raw.get("nextPageToken")
    if token is not None and not isinstance(token, str):
        return None
    return processes, token or None


def collect_candidates(transport, pages):
    """最近の実行履歴を最大 ``pages`` ページまで辿り，候補を件数順に返す．

    返り値は ``{"candidates": [{"name": ..., "count": ...}, ...],
    "truncated": bool, "status": "ok" | "partial" | "failed"}`` だけである．
    候補は件数の降順，同件数は名前の昇順．名前が空・非文字列の実行記録は数えない．

    - 自然に最終ページまで辿れた場合は ``ok``．
    - ページ上限に達したが続きがある場合は ``ok`` のまま ``truncated=True``．
    - トークンが循環した，または途中のページで失敗・不正応答だった場合は，
      読めた分を残して ``partial`` とし ``truncated=True`` とする．
    - 最初のページから失敗・不正応答の場合は ``failed`` とする．
    - ``pages`` が1以上の整数でない，或いは接続に ``get_json`` が無い場合は，
      呼び出さずに ``failed`` を返す．トークン循環時も同じページを再取得しない．
    """
    if type(pages) is not int or pages < 1:
        return {"candidates": [], "truncated": False, "status": "failed"}
    get_json = getattr(transport, "get_json", None)
    if not callable(get_json):
        return {"candidates": [], "truncated": False, "status": "failed"}

    counts, seen_tokens, fetched, token = {}, set(), 0, None
    truncated, status = False, "ok"
    while fetched < pages:
        params = {"fields": _FIELDS, "pageSize": "50"}
        if token is not None:
            seen_tokens.add(token)
            params["pageToken"] = token
        try:
            raw = get_json(_PROCESSES_URL, params)
        except Exception:
            return _failed(counts, fetched)
        page = _valid_page(raw)
        if page is None:
            return _failed(counts, fetched)
        processes, next_token = page
        fetched += 1
        for entry in processes:
            if not isinstance(entry, dict):
                continue
            name = entry.get("projectName")
            if isinstance(name, str) and name:
                counts[name] = counts.get(name, 0) + 1
        if next_token is None:
            break
        if next_token in seen_tokens:
            return _result(counts, True, "partial")
        if fetched >= pages:
            truncated = True
            break
        token = next_token
    return _result(counts, truncated, status)

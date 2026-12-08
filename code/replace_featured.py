"""把 Minecraft 伺服器分頁的精選伺服器改成 featured.json 裡設定的伺服器。

做法（以 The Hive 為範本，key = 範本的 experienceId）：
  - 最上方大卡片（ExperienceFab）：取代成你的伺服器。
  - 下方各列表（所有伺服器 / 熱門…）：原本的 Hive 保留，另外「新增」一張你的伺服器卡片放在最前面。
  - discovery/blob：保留 Hive，另外加一筆你的伺服器（位址 / port）。
你的伺服器用一個假的 experienceId（由範本 id + 主機名算出來）。遊戲之後拿這個假 id 去問官方
（加入、詳細頁…）時，請求會被換回範本 id 送出，回應再把位址 / 文字 / id 換成你的，
所以真的 Hive 不受影響，照樣能進。
"""
import copy
import json
import logging
import os
import re
import uuid

from mitmproxy import http

HERE = os.path.dirname(os.path.abspath(__file__))
# 自動更新下載的設定放在 cache\；沒有的話用隨附的預設設定。
CACHE_CONFIG = os.path.join(HERE, "cache", "featured.json")
DEFAULT_CONFIG = os.path.join(HERE, "featured.json")


def _config_path():
    return CACHE_CONFIG if os.path.isfile(CACHE_CONFIG) else DEFAULT_CONFIG


def _load():
    """回傳 {範本id: rep}，並在 rep 裡補上 fake_id。"""
    with open(_config_path(), encoding="utf-8") as f:
        reps = json.load(f)["replacements"]
    for base, rep in reps.items():
        rep["fake_id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, f"mcfp:{base}:{rep['host']}"))
    return reps


def _set_localized(d, text):
    """Title / Description 這種 {"NEUTRAL": ..., "en_US": ..., ...} 全部換掉。"""
    if isinstance(d, dict):
        for k in list(d.keys()):
            d[k] = text
        return d
    return {"NEUTRAL": text, "neutral": text}


# ---------------------------------------------------------------- 圖片
# 本機圖片：改寫成這個假網址，遊戲來抓時由 request() 直接回傳本機檔案。
LOCAL_IMG_HOST = "cdn.gatherings.franchise.minecraft-services.net"
LOCAL_IMG_PREFIX = "/__mcfp__/"
_local_images = {}  # token -> 本機檔案路徑


def _image_url(src):
    """src 可以是 https 網址，或相對於本資料夾的本機圖片路徑。回傳要寫進 JSON 的網址。"""
    if not src:
        return None
    if src.startswith("http://") or src.startswith("https://"):
        return src
    path = src if os.path.isabs(src) else os.path.join(os.path.dirname(_config_path()), src)
    if not os.path.isfile(path):
        _diag(f"IMG_MISSING\t{path}")
        return None
    import hashlib
    with open(path, "rb") as f:
        token = hashlib.sha1(f.read()).hexdigest()[:16]  # 換圖就換網址，避開遊戲快取
    _local_images[token] = path
    ext = os.path.splitext(path)[1].lower() or ".png"
    return f"https://{LOCAL_IMG_HOST}{LOCAL_IMG_PREFIX}{token}{ext}"


def _rep_image(rep, kind):
    imgs = rep.get("images") or {}
    return _image_url(imgs.get(kind) or rep.get("image_url"))


def _set_image(img, url):
    if url and isinstance(img, dict):
        for size in ("full", "half", "quarter"):
            if isinstance(img.get(size), dict):
                img[size]["url"] = url


# ---------------------------------------------------------------- 內容修改
def _patch_blob_item(item, rep):
    dp = item.setdefault("DisplayProperties", {})
    dp["url"] = rep["host"]
    dp["port"] = int(rep["port"])
    dp["whitelistUrl"] = rep["host"]
    dp["allowListUrl"] = rep["host"]
    dp["creatorName"] = rep["name"]
    if "news" in dp:
        dp["news"] = rep.get("motd", rep["name"])
    if "newsTitle" in dp:
        dp["newsTitle"] = rep["name"]
    item["Title"] = _set_localized(item.get("Title"), rep["name"])
    item["Description"] = _set_localized(item.get("Description"), rep.get("description", rep["name"]))


def patch_blob(data, reps):
    """保留範本那筆，另外複製一筆成你的伺服器（用假 id）。"""
    items = data.get("data", {}).get("Items", [])
    n = 0
    for base, rep in reps.items():
        fake = rep["fake_id"]
        if any(i.get("Id") == fake for i in items):
            continue
        src = next((i for i in items if i.get("Id") == base), None)
        if src is None:
            continue
        clone = copy.deepcopy(src)
        clone["Id"] = fake
        clone.setdefault("DisplayProperties", {})["experienceId"] = fake
        _patch_blob_item(clone, rep)
        items.insert(items.index(src), clone)
        n += 1
    if n and isinstance(data["data"].get("Count"), int):
        data["data"]["Count"] += n
    return n


def _patch_experience(exp, rep):
    exp.setdefault("title", {})["value"] = rep["name"]
    exp["creatorName"] = rep["name"]
    if isinstance(exp.get("description"), dict):
        exp["description"]["value"] = rep.get("description", rep["name"])
    listing = exp.get("listing")
    if isinstance(listing, dict):
        if isinstance(listing.get("motd"), dict):
            listing["motd"]["value"] = rep.get("motd", rep["name"])
        _set_image(listing.get("displayImage"), _rep_image(rep, "listing"))
    _set_image(exp.get("backgroundImage"), _rep_image(rep, "background"))
    _set_image(exp.get("logoImage"), _rep_image(rep, "logo"))
    if not rep.get("keep_activities", True) and "activities" in exp:
        exp["activities"] = []


def _to_fake(exp, base, rep):
    """把一張卡片變成你的伺服器：改文字圖片，id 換成假 id（含 linksTo 裡的明碼 id）。"""
    _patch_experience(exp, rep)
    exp["experienceId"] = rep["fake_id"]
    lt = exp.get("linksTo")
    if isinstance(lt, dict) and isinstance(lt.get("id"), str):
        lt["id"] = lt["id"].replace(base, rep["fake_id"])


def _find_experience(o, eid):
    """在整份排版裡找 experienceId == eid 的卡片資料（列表裡的那種）。"""
    if isinstance(o, dict):
        if o.get("experienceId") == eid and "title" in o:
            return o
        for v in o.values():
            r = _find_experience(v, eid)
            if r is not None:
                return r
    elif isinstance(o, list):
        for v in o:
            r = _find_experience(v, eid)
            if r is not None:
                return r
    return None


def _top_from_other(top, src, base, rep):
    """大卡片輪到別家：用範本（Hive）的列表卡片當底，圖片 / 描述欄位沿用原大卡片的格式，再改成你的。"""
    new = copy.deepcopy(src)
    for k in ("backgroundImage", "logoImage", "description"):
        if k in top:
            new[k] = copy.deepcopy(top[k])
    new["activities"] = []  # 別家的玩法清單不能留著
    _to_fake(new, base, rep)
    return new


def patch_layout(data, reps):
    """伺服器分頁：最上方 ExperienceFab 一律換成你的伺服器（不管輪到哪家），列表裡新增一張。"""
    n = 0
    top_rep = next(iter(reps.items()), None)  # 大卡片只能放一個，用第一個設定

    def walk(o):
        nonlocal n
        if isinstance(o, dict):
            exp = o.get("experience")
            if o.get("$type") == "ExperienceFab" and isinstance(exp, dict) and top_rep:
                base, rep = top_rep
                eid = exp.get("experienceId")
                if eid == base:
                    _to_fake(exp, base, rep)
                    n += 1
                elif eid != rep["fake_id"] and rep.get("replace_top", True):
                    src = _find_experience(data, base)
                    if src is not None:
                        o["experience"] = _top_from_other(exp, src, base, rep)
                        n += 1
            pe = o.get("pagedExperiences")
            exps = pe.get("experiences") if isinstance(pe, dict) else None
            if isinstance(exps, list):
                for base, rep in reps.items():
                    # 範本（Hive）本身移到這些列表的最前面
                    if o.get("id") in rep.get("base_to_top_lists", []):
                        src = next((e for e in exps if isinstance(e, dict) and e.get("experienceId") == base), None)
                        if src is not None and exps.index(src) != 0:
                            exps.remove(src)
                            exps.insert(0, src)
                            n += 1
                    if o.get("id") not in rep.get("add_to_lists", ["PortalsTrendingPreFab"]):
                        continue
                    if any(isinstance(e, dict) and e.get("experienceId") == rep["fake_id"] for e in exps):
                        continue
                    src = next((e for e in exps if isinstance(e, dict) and e.get("experienceId") == base), None)
                    if src is None:
                        continue
                    clone = copy.deepcopy(src)
                    _to_fake(clone, base, rep)
                    exps.insert(0, clone)
                    n += 1
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in list(o):
                walk(v)

    walk(data)
    return n


def patch_marked(text, base, rep):
    """請求原本是問「假 id」、被我們換成範本 id 送出的：回應整個當成你的伺服器。"""
    try:
        data = json.loads(text)

        def walk(o):
            if isinstance(o, dict):
                if o.get("experienceId") == base and "title" in o:
                    _patch_experience(o, rep)
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)

        walk(data)
        text = json.dumps(data, ensure_ascii=False)
    except ValueError:
        pass
    if rep.get("original_host"):
        text = text.replace(rep["original_host"], rep["host"])
    return re.sub(re.escape(base), rep["fake_id"], text, flags=re.I)


# ---------------------------------------------------------------- 記錄
DIAG = os.path.join(HERE, "replace-log.txt")


def _diag(line):
    # 預設不記錄；在本資料夾放一個 debug.flag 檔才會寫 replace-log.txt
    if not os.path.exists(os.path.join(HERE, "debug.flag")):
        return
    import time
    with open(DIAG, "a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%H:%M:%S')}\t{line}\n")


# ---------------------------------------------------------------- hooks
def _serve_local_image(flow):
    token = os.path.splitext(flow.request.path[len(LOCAL_IMG_PREFIX):].split("?")[0])[0]
    path = _local_images.get(token)
    if not path:  # mitmweb 重啟過，記憶體裡沒有對照表：重讀設定檔建表
        for rep in _load().values():
            for src in list((rep.get("images") or {}).values()) + [rep.get("image_url")]:
                _image_url(src)
        path = _local_images.get(token)
    if path and os.path.isfile(path):
        with open(path, "rb") as f:
            body = f.read()
        ctype = "image/jpeg" if path.lower().endswith((".jpg", ".jpeg")) else "image/png"
        flow.response = http.Response.make(200, body, {"Content-Type": ctype, "Cache-Control": "max-age=86400"})
        _diag(f"IMG_SERVED\t{path}\t{len(body)} bytes")
    else:
        flow.response = http.Response.make(404, b"not found", {"Content-Type": "text/plain"})
        _diag(f"IMG_404\t{token}")


def request(flow: http.HTTPFlow):
    # 診斷用：記下遊戲實際去連哪裡（只記主機和路徑，不記權杖）
    _diag(f"REQ\t{flow.request.method}\t{flow.request.pretty_host}:{flow.request.port}{flow.request.path.split('?')[0][:120]}")
    if flow.request.pretty_host == LOCAL_IMG_HOST and flow.request.path.startswith(LOCAL_IMG_PREFIX):
        _serve_local_image(flow)
        return
    if not flow.request.pretty_host.endswith("minecraft-services.net"):
        return
    try:
        reps = _load()
    except Exception as e:
        _diag(f"CONFIG_ERR\t{e!r}")
        return
    body = flow.request.get_text(strict=False) or ""
    for base, rep in reps.items():
        fake = rep["fake_id"]
        if fake in flow.request.path or fake in body:
            flow.request.path = flow.request.path.replace(fake, base)
            if fake in body:
                flow.request.text = body.replace(fake, base)
            flow.metadata["mcfp_base"] = base
            _diag(f"MARK\t{flow.request.pretty_host}{flow.request.path.split('?')[0][:120]}\t假 id → 範本 id")
            break


def response(flow: http.HTTPFlow):
    host, path = flow.request.pretty_host, flow.request.path
    if flow.response is None:
        return
    p = path.split("?")[0]
    try:
        reps = _load()
        base = flow.metadata.get("mcfp_base")
        is_tab = host == "layout.mktpl.minecraft-services.net" and (
            p.startswith("/api/v1.0/layout/ServerTab") or p.startswith("/api/v1.0/layout/fabs"))

        if base and not is_tab:
            # 加入 / 詳細頁等：問的是你的伺服器 → 整個回應換成你的
            flow.response.text = patch_marked(flow.response.get_text(strict=False) or "", base, reps[base])
            _diag(f"PATCH\tmarked\t{host}{p}\tstatus {flow.response.status_code}")
            return
        if flow.response.status_code != 200:
            return
        if host.endswith(".franchise.minecraft-services.net") and p.startswith("/api/v2.0/discovery/blob/client"):
            kind, fn = "discovery", patch_blob
        elif is_tab:
            kind, fn = "layout:" + p.rsplit("/", 1)[-1], patch_layout
        else:
            return
        data = json.loads(flow.response.get_text())
        n = fn(data, reps)
        flow.response.text = json.dumps(data, ensure_ascii=False)
        logging.info(f"[featured] {kind}: 改了 {n} 處")
        _diag(f"PATCH\t{kind}\t{host}{p}\t改了 {n} 處")
    except Exception as e:  # 出錯就放行原本的回應，不讓遊戲壞掉
        logging.error(f"[featured] 修改失敗，保留原回應：{e!r}")
        _diag(f"PATCH_ERR\t{host}{p}\t{e!r}")

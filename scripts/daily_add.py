#!/usr/bin/env python3
"""
偉人録：毎日、いくつかの分野で新しい人物を探して Supabase に追加する。（Gemini 無料枠向け）

流れ
  1. マスターアカウントで Supabase にログインする
  2. すでに登録されている人物の名前を全件取る（重複を避けるため）
  3. 分野ごとに Gemini へ「まだいない人物を N 人」と頼む
  4. 返ってきた人物を、こちらで検査する
       - 形式、生没年の矛盾、すでに登録済み、確信度
       - Wikidata（公開の百科データ）で、生年・没年が一致するか、人物として実在するか、
         十分に知られているか（Wikipedia の言語版の数）を確かめる
  5. 通ったものだけを Supabase に保存する。id は auto_ から始まる（あとでまとめて消せる）

無料枠の Gemini では Google 検索による裏づけが使えない。そのかわりに、手順4で Wikidata と照合する。

必要な環境変数（GitHub の Secrets に入れる）
  GEMINI_API_KEY, SUPABASE_URL, SUPABASE_ANON_KEY, MASTER_EMAIL, MASTER_PASSWORD

任意の環境変数
  PER_CATEGORY     1分野あたりの人数（既定 3）
  GEMINI_MODEL     使うモデル。カンマ区切りで複数。上から順に使い、上限に達したら次へ移る
  USE_SEARCH       true で Google 検索の裏づけを使う（有料枠のみ。既定 false）
  USE_WIKIDATA     false にすると Wikidata の照合を行わない（既定 true。切らないこと）
  MIN_SITELINKS    Wikipedia の言語版がいくつ以上あれば「知られている」とするか（既定 15）
  MAX_GEMINI_CALLS 1回の実行で Gemini を呼ぶ上限（既定 16）
  DRY_RUN          true なら保存せず、結果の表示だけ行う
  ONLY_CATS        「小説,詩」のように、分野を絞る
  STOP_AT_TOTAL    登録の総数がこれに達したら追加を止める（既定 6000）
  MAX_TOTAL        1回の実行で追加する上限（既定 60）
  CONTEMPORARY     false にすると「現代の著名人」の枠を使わない（既定 true）
  CONTEMPORARY_PER_DAY  その枠で1日に追加する人数（既定 1）
  MIN_SITELINKS_NOW     その枠での「知られている」の基準（既定 30）
  CONTEMPORARY_MIN_BIRTH その枠で認める生年の下限（既定 1940）
"""
import os, sys, json, re, time, datetime, urllib.request, urllib.error, urllib.parse

# 分野 → 範囲の説明。アプリの分野名とそろえてある（保存時の制約と一致していること）。
CATS = {
    "小説": "小説家（世界の古典から現代まで）",
    "哲学": "哲学者・思想家",
    "詩": "詩人（短歌・和歌・俳句の作家は除く）",
    "芸術": "画家・彫刻家・建築家・写真家など、美術と建築の作家",
    "自然科学": "数学・物理・化学・生物・天文・医学などの科学者",
    "社会科学": "経済学・社会学・心理学・歴史学・人類学・法学などの学者",
    "政治家": "各国の政治家・統治者・指導者",
    "経済界": "実業家・企業家・金融家",
    "映画": "映画監督・映画人",
}

ERAS = ["古代（紀元後500年ごろまで）", "中世（500〜1500年ごろ）", "近世（1500〜1800年ごろ）",
        "十九世紀", "二十世紀前半", "二十世紀後半から現代"]

MARK = "（自動追加・要確認）"
UA = {"User-Agent": "IjinrokuBot/1.0 (personal hobby project; run from GitHub Actions)"}

SCHEMA = {
    "type": "object",
    "properties": {"people": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "english_name": {"type": "string"},
            "birth_year": {"type": "integer"},
            "birth_is_bc": {"type": "boolean"},
            "death_year": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            "death_is_bc": {"type": "boolean"},
            "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
            "summary": {"type": "string"},
        },
        "required": ["name", "english_name", "birth_year", "birth_is_bc", "death_year",
                     "death_is_bc", "confidence", "summary"],
    }}},
    "required": ["people"],
}


SCHEMA_NOW = json.loads(json.dumps(SCHEMA))
_item = SCHEMA_NOW["properties"]["people"]["items"]
_item["properties"]["unsettled_reason"] = {"type": "string"}
_item["required"] = _item["required"] + ["unsettled_reason"]


def log(*a):
    print(*a, flush=True)


def env(name, default=None, required=False):
    v = os.environ.get(name, default)
    if required and not v:
        log(f"環境変数 {name} が設定されていません。")
        sys.exit(1)
    return v


def http_json(method, url, headers=None, body=None, timeout=180, retries=4):
    """JSONでやりとりする。混み合い・一時的な失敗は、間をあけてやり直す。戻り値は (状態番号, 本文)。"""
    data = None if body is None else json.dumps(body).encode("utf-8")
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    last = (0, "不明なエラー")
    for i in range(retries):
        req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                txt = r.read().decode("utf-8", "replace")
                try:
                    return r.status, (json.loads(txt) if txt else None)
                except ValueError:
                    return r.status, {"_text": txt[:500]}
        except urllib.error.HTTPError as e:
            txt = e.read().decode("utf-8", "replace")
            last = (e.code, txt[:500])
            if e.code in (500, 502, 503, 504) and i < retries - 1:
                time.sleep(4 * (2 ** i))
                continue
            if e.code == 429 and i < 1:                 # 一時的な混雑かもしれないので、1回だけ待つ
                time.sleep(20)
                continue
            return e.code, {"_error": txt[:500]}
        except (urllib.error.URLError, TimeoutError) as e:
            last = (0, str(e))
            time.sleep(3 * (2 ** i))
    return last[0], {"_error": str(last[1])[:500]}


# ---------------- Supabase ----------------
def sb_login(url, key, email, password):
    st, j = http_json("POST", f"{url}/auth/v1/token?grant_type=password", {"apikey": key},
                      {"email": email, "password": password})
    if st != 200 or not j or "access_token" not in j:
        log("Supabase にログインできませんでした:", st, (j or {}).get("_error", ""))
        sys.exit(1)
    return j["access_token"], j["user"]["id"]


def sb_fetch_all(url, key, token):
    """1回1000行の上限があるので、取り尽くすまで続ける。"""
    out, off = [], 0
    while True:
        st, rows = http_json("GET", f"{url}/rest/v1/ijin?select=id,cat,name&order=id.asc&limit=1000&offset={off}",
                             {"apikey": key, "Authorization": f"Bearer {token}"})
        if st != 200 or not isinstance(rows, list):
            log("既存の記録を取れませんでした:", st, rows)
            sys.exit(1)
        if not rows:
            break
        out.extend(rows)
        off += len(rows)
    return out


def sb_insert(url, key, token, rows):
    st, j = http_json("POST", f"{url}/rest/v1/ijin",
                      {"apikey": key, "Authorization": f"Bearer {token}", "Prefer": "return=minimal"}, rows)
    return st in (200, 201, 204), j


# ---------------- Gemini ----------------
def build_prompt(cat, scope, existing, n, era, avoid=()):
    names = "、".join(existing) if existing else "（まだいない）"
    avoid_txt = ("\n次の人物は、すでに候補にしたので除くこと：" + "、".join(avoid)) if avoid else ""
    return f"""あなたは「偉人録」という、人類史の人物を時代順に記録するサイトの編集者です。
分野「{cat}」（{scope}）に入る人物を、新しく{n}人、提案してください。

条件
- 実在し、評価がすでに定まっている人物だけ。世界の百科事典に必ず載っているような「誰しも認める偉人」であること。
- 下の「登録済み」にいない人物。同じ人の別の表記（略称・原語・敬称つき）も重複とみなす。{avoid_txt}
- 国・性別・時代が偏らないように。今日は特に「{era}」の人物を優先する。ただし、この分野にその時代の人物がふさわしくない場合は、他の時代でよい。
- 生年と没年は、あなたが確実に知っているものだけを書く。うろ覚えの人物は選ばない。あとで公開の百科データと照合し、食い違えば捨てられる。
- english_name は、英語版Wikipediaの見出しになっている綴りを書く（例："Leo Tolstoy"）。
- 存命の人物は death_year を null にする。亡くなっている人は必ず没年を書く。
- 紀元前の生年・没年は、年の数を正の数にして birth_is_bc / death_is_bc を true にする。
- 確かな情報だけを書けた人物は confidence を "high"、少しでも迷いがあれば "medium" か "low" にする。
- summary は日本語で、2〜3文（80〜250字）。その人が何を成し、何で知られるかを具体的に書く。
  断定できないことは「とされる」と書く。評価が分かれる人物は、功績と批判の両方を事実として書く。
  詩や小説など著作権のある作品の引用はしない。
- name は、日本で最も通用している表記にする（例：「ピーテル・ブリューゲル（父）」）。

登録済み（{cat}）：{names}

結果は指定のJSONで返すこと。"""


def build_prompt_now(cat, scope, existing, recent_now, n, this_year, min_birth, avoid=()):
    names = "、".join(existing) if existing else "（まだいない）"
    recent = "、".join(recent_now) if recent_now else "（まだない）"
    avoid_txt = ("\n次の人物は、すでに候補にしたので除くこと：" + "、".join(avoid)) if avoid else ""
    return f"""あなたは「偉人録」という、人類史の人物を時代順に記録するサイトの編集者です。
今回は特別な枠で、分野「{cat}」（{scope}）から、現代の人物を{n}人、提案してください。

この枠の趣旨
- 名前が世界的によく知られているが、歴史的な評価はまだ定まっていない人物。
- 現在も活動している人物、または、ここ10年ほどのうちに亡くなった人物。生まれは{min_birth}年以降。
- 功績と、批判や論争の両方が、いま進行形で語られている公人であること。

条件
- 実在の公人だけ。一般人は選ばない。{this_year - 25}年より後に生まれた人物は選ばない。
- 犯罪の捜査や裁判が進行中の人物、重大な疑惑が未解決の人物は選ばない。
- 政治的な立場（右・左）、国、性別が偏らないように。下の「最近この枠で追加した人物」と、国や立場が重ならないようにする。
- 下の「登録済み」にいない人物。同じ人の別の表記も重複とみなす。{avoid_txt}
- 生年は、あなたが確実に知っているものだけを書く。あとで公開の百科データと照合し、食い違えば捨てられる。
- english_name は、英語版Wikipediaの見出しになっている綴りを書く。
- 存命の人物は death_year を null にする。
- 確かな情報だけを書けた人物は confidence を "high"、迷いがあれば "medium" か "low" にする。
- summary は日本語で、2〜4文（80〜300字）。事実だけを書く。その人が何を成し、何で知られるかを、具体的に。
  功績と、批判や論争の両方を、同じ重さで、事実として書く。評価や推測、断定的な形容は書かない。
  確認できないことは書かない。「〜とされる」は、出典のある話に限る。
- unsettled_reason は、日本語で1〜2文（20〜150字）。どの点で評価が分かれているかを、中立に書く。
- name は、日本で最も通用している表記にする。

最近この枠で追加した人物：{recent}
登録済み（{cat}）：{names}

結果は指定のJSONで返すこと。"""


def validate_now(p, seen_norm, this_year, min_birth):
    why = validate(p, seen_norm, this_year)
    if why:
        return why
    by, dy = int(p["birth_year"]), p.get("death_year")
    if p["birth_is_bc"] or by < min_birth:
        return f"{min_birth}年より前の生まれ（現代の枠ではない）"
    if by > this_year - 25:
        return "若すぎる"
    if dy is not None and int(dy) < this_year - 15:
        return "亡くなって15年以上たっている（現代の枠ではない）"
    r = str(p.get("unsettled_reason", "")).strip()
    if not (10 <= len(r) <= 250):
        return "評価が分かれる点の記述がない"
    return None


def extract_json(text):
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.S)
    i, k = t.find("{"), t.rfind("}")
    if i < 0 or k < i:
        raise ValueError("JSONが見つかりません")
    return json.loads(t[i:k + 1])


class Gemini:
    """モデルを上から順に使う。無料枠は、モデルごとに1日の回数が決まっているので、
    上限（429）や使えない（404・403）モデルに当たったら、次のモデルへ移る。"""

    def __init__(self, key, models, use_search, max_calls):
        self.key, self.models, self.use_search = key, models, use_search
        self.max_calls, self.calls, self.i = max_calls, 0, 0
        self.exhausted = False

    def _one(self, model, prompt, schema=None):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        # temperature などの指定は、新しいモデルで無視される・エラーになるため付けない
        body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json", "responseJsonSchema": schema or SCHEMA}}
        if self.use_search:
            body["tools"] = [{"google_search": {}}]
        st, j = http_json("POST", url, {"x-goog-api-key": self.key}, body)
        if st == 400:
            # 構造化出力が使えない場合の退避：JSON指定を外し、本文から取り出す
            body.pop("generationConfig", None)
            st, j = http_json("POST", url, {"x-goog-api-key": self.key}, body)
        if st != 200 or not isinstance(j, dict):
            return st, [], False, f"HTTP {st} {(j or {}).get('_error', '')}"[:300]
        cands = j.get("candidates") or []
        if not cands:
            return 200, [], False, "候補がありません（安全性の制限など）"
        cand = cands[0]
        text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts", []))
        gm = cand.get("groundingMetadata") or {}
        grounded = bool(gm.get("webSearchQueries") or gm.get("groundingChunks"))
        try:
            return 200, extract_json(text).get("people", []), grounded, None
        except ValueError as e:
            return 200, [], grounded, f"返答を読み取れません: {e}"

    def ask(self, prompt, schema=None):
        """戻り値: (人物のリスト, 検索で裏づけを取ったか, エラー文)"""
        while self.i < len(self.models):
            if self.calls >= self.max_calls:
                self.exhausted = True
                return [], False, f"Geminiの呼び出し上限（{self.max_calls}回）に達した"
            model = self.models[self.i]
            self.calls += 1
            st, people, grounded, err = self._one(model, prompt, schema)
            if st in (429, 404, 403):
                log(f"    （{model} は使えない：HTTP {st}。次のモデルへ）")
                self.i += 1
                continue
            return people, grounded, err
        self.exhausted = True
        return [], False, "使えるモデルがなくなった（1日の上限に達したなど）"


# ---------------- Wikidata（公開の百科データ）で裏をとる ----------------
WD_API = "https://www.wikidata.org/w/api.php"


def wd_call(params):
    q = urllib.parse.urlencode({**params, "format": "json"})
    st, j = http_json("GET", f"{WD_API}?{q}", UA, retries=3)
    time.sleep(0.4)                                           # 相手に負担をかけない
    return j if st == 200 and isinstance(j, dict) else None


def wd_search(term, lang):
    j = wd_call({"action": "wbsearchentities", "search": term, "language": lang,
                 "uselang": lang, "type": "item", "limit": 6})
    return [x["id"] for x in (j or {}).get("search", []) if "id" in x]


def wd_entities(ids):
    j = wd_call({"action": "wbgetentities", "ids": "|".join(ids), "props": "claims|sitelinks"})
    return (j or {}).get("entities", {}) or {}


def wd_years(entity, prop):
    """(符号つきの年, 精度) のリスト。紀元前は負。精度 9=年、8=十年、7=世紀。"""
    out = []
    for c in (entity.get("claims") or {}).get(prop, []):
        v = ((c.get("mainsnak") or {}).get("datavalue") or {}).get("value")
        if not isinstance(v, dict) or "time" not in v:
            continue
        m = re.match(r"([+-])(\d+)-", v["time"])
        if not m:
            continue
        y = int(m.group(2))
        out.append((-y if m.group(1) == "-" else y, v.get("precision", 9)))
    return out


def wd_is_human(entity):
    for c in (entity.get("claims") or {}).get("P31", []):
        v = ((c.get("mainsnak") or {}).get("datavalue") or {}).get("value")
        if isinstance(v, dict) and v.get("id") == "Q5":
            return True
    return False


def year_ok(claimed, found, precision, is_bc):
    tol = {11: 0, 10: 0, 9: 0, 8: 10, 7: 100}.get(precision)
    if tol is None:
        return False
    if is_bc or found < 0:
        tol = max(tol, 2)                                    # 紀元前は、年の数え方の差があるので少し許す
    return abs(claimed - found) <= tol


def wd_verify(p, min_links):
    """戻り値: (通ったか, 理由, 情報)"""
    by, bbc = int(p["birth_year"]), bool(p["birth_is_bc"])
    b = -by if bbc else by
    dy = p.get("death_year")
    dbc = bool(p.get("death_is_bc"))
    d = None if dy is None else (-int(dy) if dbc else int(dy))

    ids = []
    en = str(p.get("english_name") or "").strip()
    ja = re.sub(r"[（(][^）)]*[）)]", "", str(p["name"])).strip()
    for term, lang in ((en, "en"), (ja, "ja")):
        if term:
            ids += wd_search(term, lang)
    ids = list(dict.fromkeys(ids))[:8]
    if not ids:
        return False, "Wikidataに見つからない", None
    ents = wd_entities(ids)
    best = None
    for qid, e in ents.items():
        if not wd_is_human(e):
            continue
        births = wd_years(e, "P569")
        if not any(year_ok(b, y, pr, bbc) for y, pr in births):
            continue
        links = len(e.get("sitelinks") or {})
        if best is None or links > best[1]:
            best = (qid, links, e)
    if not best:
        return False, "生年がWikidataと合わない（または人物として見つからない）", None
    qid, links, e = best
    deaths = wd_years(e, "P570")
    if d is None:
        if deaths:
            return False, "Wikidataでは没年があり、存命ではない", None
    else:
        if not deaths:
            return False, "Wikidataに没年がない", None
        if not any(year_ok(d, y, pr, dbc) for y, pr in deaths):
            return False, "没年がWikidataと合わない", None
    if links < min_links:
        return False, f"Wikipediaの言語版が{links}個で、{min_links}個に満たない", None
    return True, None, {"qid": qid, "links": links}


# ---------------- 検査 ----------------
def normalize(name):
    s = re.sub(r"[（(][^）)]*[）)]", "", str(name))          # 括弧の中は落とす
    s = re.sub(r"[\s\u3000・･·.\-‐ー＝=]", "", s)             # 空白・中黒・記号
    return s.lower()


def validate(p, seen_norm, this_year):
    """問題があれば理由の文字列、通れば None。"""
    try:
        name = str(p["name"]).strip()
        by, bbc = int(p["birth_year"]), bool(p["birth_is_bc"])
        dy = p.get("death_year")
        dbc = bool(p.get("death_is_bc"))
        conf = p.get("confidence")
        summary = str(p["summary"]).strip()
    except (KeyError, TypeError, ValueError):
        return "形式が違う"
    if not name or len(name) > 40:
        return "名前が不正"
    if conf != "high":
        return f"確信度が{conf}"
    if by <= 0 or (bbc and by > 4000) or (not bbc and by > 2010):
        return "生年が範囲外"
    b = -by if bbc else by
    if dy is None:
        if bbc or by < 1930:
            return "1930年より前の生まれなのに没年がない"
    else:
        try:
            dy = int(dy)
        except (TypeError, ValueError):
            return "没年が不正"
        if dy <= 0 or (not dbc and dy > this_year):
            return "没年が範囲外"
        d = -dy if dbc else dy
        if d < b:
            return "没年が生年より前"
        if d - b > 125:
            return "享年が長すぎる"
    if not (30 <= len(summary) <= 700):
        return "説明文の長さが不適切"
    n = normalize(name)
    if not n or n in seen_norm:
        return "すでに登録されている"
    return None


def make_record(p, cat, rec_id, owner, qid=None, now_year=None):
    dy = p.get("death_year")
    mark = MARK if not qid else f"（自動追加・要確認／Wikidata {qid}）"
    body = str(p["summary"]).strip()
    if now_year:                      # 現代の人物の枠
        body += "\n評価が分かれる点：" + str(p.get("unsettled_reason", "")).strip()
        body += f"\n（評価は定まっていない。{now_year}年時点の記述）"
        mark = mark.replace("自動追加・", "自動追加・現代の人物・")
    return {
        "id": rec_id, "cat": cat, "name": str(p["name"]).strip(),
        "year": int(p["birth_year"]), "bc": bool(p["birth_is_bc"]), "month": None, "day": None,
        "d_year": int(dy) if dy is not None else None,
        "d_bc": bool(p.get("death_is_bc")) if dy is not None else False,
        "d_month": None, "d_day": None,
        "note": body + "\n" + mark,
        "owner": owner,
    }


# ---------------- 本体 ----------------
def main():
    gem_key = env("GEMINI_API_KEY", required=True)
    sb_url = env("SUPABASE_URL", required=True).strip().rstrip("/")
    sb_url = re.sub(r"/(rest|auth)/v1/?$", "", sb_url)
    sb_key = env("SUPABASE_ANON_KEY", required=True).strip()
    email = env("MASTER_EMAIL", required=True)
    password = env("MASTER_PASSWORD", required=True)

    per = int(env("PER_CATEGORY", "3") or 3)
    models = [m.strip() for m in (env("GEMINI_MODEL", "gemini-3.6-flash,gemini-3.8-flash,gemini-3.5-flash-lite")
                                  or "").split(",") if m.strip()]
    use_search = (env("USE_SEARCH", "false") or "false").lower() == "true"
    use_wd = (env("USE_WIKIDATA", "true") or "true").lower() != "false"
    min_links = int(env("MIN_SITELINKS", "15") or 15)
    max_calls = int(env("MAX_GEMINI_CALLS", "16") or 16)
    dry = (env("DRY_RUN", "false") or "false").lower() == "true"
    stop_at = int(env("STOP_AT_TOTAL", "6000") or 6000)
    max_total = int(env("MAX_TOTAL", "60") or 60)
    only = [c.strip() for c in (env("ONLY_CATS", "") or "").split(",") if c.strip()]

    today = datetime.date.today()
    this_year = today.year
    cat_names = list(CATS)
    todo = [c for c in cat_names if (not only or c in only)]
    rot = today.timetuple().tm_yday % max(len(todo), 1)       # 途中で上限に当たっても、毎日違う分野から始める
    todo = todo[rot:] + todo[:rot]
    log(f"{today}  モデル={'→'.join(models)}  検索={'あり' if use_search else 'なし'}  "
        f"Wikidata照合={'あり' if use_wd else 'なし'}  1分野{per}人  {'試運転（保存しません）' if dry else '本番'}")
    if not use_wd and not use_search:
        log("注意: 検索も Wikidata 照合も使わないので、生没年の誤りを検出できません。")

    token, uid = sb_login(sb_url, sb_key, email, password)
    existing = sb_fetch_all(sb_url, sb_key, token)
    total = len(existing)
    log(f"登録済み {total} 名")
    if total >= stop_at:
        log(f"登録数が上限 {stop_at} に達しているため、今日は追加しません。")
        return

    seen_norm = {normalize(r["name"]) for r in existing}
    ids = {r["id"] for r in existing}
    by_cat = {c: [] for c in CATS}
    for r in existing:
        if r["cat"] in by_cat:
            by_cat[r["cat"]].append(r["name"])

    gem = Gemini(gem_key, models, use_search, max_calls)
    added, report = [], []
    stamp = today.strftime("%Y%m%d")

    # ---- 現代の著名人の枠（名前は著名だが、評価が定まっていない人物）。割り当てを使い切る前に、先に行う ----
    if (env("CONTEMPORARY", "true") or "true").lower() != "false":
        n_now = int(env("CONTEMPORARY_PER_DAY", "1") or 1)
        links_now = int(env("MIN_SITELINKS_NOW", "30") or 30)
        min_birth = int(env("CONTEMPORARY_MIN_BIRTH", "1940") or 1940)
        now_cats = [c for c in cat_names if (not only or c in only)]
        if now_cats and n_now > 0:
            ncat = now_cats[today.timetuple().tm_yday % len(now_cats)]
            recent_now = [r["name"] for r in existing if "_now_" in r["id"]][-12:]
            acc, inf, rej, notes = [], [], [], []
            for attempt in range(2):
                need = n_now - len(acc)
                if need <= 0 or gem.exhausted:
                    break
                prompt = build_prompt_now(ncat, CATS[ncat], by_cat[ncat], recent_now, need, this_year, min_birth,
                                          avoid=rej + [a["name"] for a in acc])
                people, grounded, err = gem.ask(prompt, SCHEMA_NOW)
                if err:
                    notes.append(f"Gemini: {err}")
                    break
                if use_search and not grounded:
                    notes.append("検索による裏づけなし（採用しない）")
                    break
                for p in people:
                    nm = str(p.get("name", "?"))
                    why = validate_now(p, seen_norm, this_year, min_birth)
                    info = None
                    if not why and use_wd:
                        ok, why, info = wd_verify(p, links_now)
                    if why:
                        notes.append(f"{nm}: {why}")
                        rej.append(nm)
                        continue
                    if len(acc) >= n_now:
                        break
                    acc.append(p)
                    inf.append(info)
                    seen_norm.add(normalize(nm))
                time.sleep(2)
            recs = []
            for k, (p, info) in enumerate(zip(acc, inf), 1):
                rid = f"auto_{stamp}_now_{k}"
                while rid in ids:
                    rid += "x"
                ids.add(rid)
                recs.append(make_record(p, ncat, rid, uid, (info or {}).get("qid"), now_year=this_year))
            if recs:
                ok = True
                if not dry:
                    ok, j = sb_insert(sb_url, sb_key, token, recs)
                    if not ok:
                        notes.append(f"保存失敗: {j}")
                if ok:
                    added.extend(recs)
            log(f"[現代の著名人／{ncat}] 追加 {len(recs)} 名" + ("".join(f"\n    - {n}" for n in notes) if notes else ""))
            report.append((f"現代／{ncat}", recs, notes))
            time.sleep(3)
    for cat in todo:
        if gem.exhausted:
            log("Geminiの上限に達したので、ここで止めます。残りの分野は明日以降。")
            break
        if len(added) >= max_total or total + len(added) >= stop_at:
            log("上限に達したので、ここで止めます。")
            break
        ci = cat_names.index(cat)
        era = ERAS[(today.timetuple().tm_yday + ci) % len(ERAS)]
        accepted, infos, rejected_names, notes = [], [], [], []
        for attempt in range(2):                     # 足りなければ、除外を伝えてもう一度だけ
            need = per - len(accepted)
            if need <= 0 or gem.exhausted:
                break
            prompt = build_prompt(cat, CATS[cat], by_cat[cat], need, era,
                                  avoid=rejected_names + [a["name"] for a in accepted])
            people, grounded, err = gem.ask(prompt)
            if err:
                notes.append(f"Gemini: {err}")
                break
            if use_search and not grounded:
                notes.append("検索による裏づけなし（採用しない）")
                break
            for p in people:
                nm = str(p.get("name", "?"))
                why = validate(p, seen_norm, this_year)
                info = None
                if not why and use_wd:
                    ok, why, info = wd_verify(p, min_links)
                if why:
                    notes.append(f"{nm}: {why}")
                    rejected_names.append(nm)
                    continue
                if len(accepted) >= per:
                    break
                accepted.append(p)
                infos.append(info)
                seen_norm.add(normalize(nm))        # 同じ回の中での重複も防ぐ
            time.sleep(2)
        recs = []
        for k, (p, info) in enumerate(zip(accepted, infos), 1):
            rid = f"auto_{stamp}_{ci:02d}_{k}"
            while rid in ids:
                rid += "x"
            ids.add(rid)
            recs.append(make_record(p, cat, rid, uid, (info or {}).get("qid")))
        if recs:
            ok = True
            if not dry:
                ok, j = sb_insert(sb_url, sb_key, token, recs)
                if not ok:
                    notes.append(f"保存失敗: {j}")
            if ok:
                added.extend(recs)
        log(f"[{cat}] 追加 {len(recs)} 名" + ("".join(f"\n    - {n}" for n in notes) if notes else ""))
        report.append((cat, recs, notes))
        time.sleep(3)

    log(f"\n合計 {len(added)} 名を{'追加する予定（試運転）' if dry else '追加しました'}。Gemini呼び出し {gem.calls} 回。")
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ:
        with open(summ, "a", encoding="utf-8") as f:
            f.write(f"## 偉人録 自動追加 {today}（{'試運転' if dry else '本番'}）\n\n"
                    f"合計 {len(added)} 名／Gemini呼び出し {gem.calls} 回\n\n")
            f.write("| 分野 | 人物 | 生没年 |\n|---|---|---|\n")
            for cat, recs, _ in report:
                for r in recs:
                    b = ("前" if r["bc"] else "") + str(r["year"])
                    d = (("前" if r["d_bc"] else "") + str(r["d_year"])) if r["d_year"] else ""
                    f.write(f"| {cat} | {r['name']} | {b}–{d} |\n")
            skipped = [(c, n) for c, _, ns in report for n in ns]
            if skipped:
                f.write("\n### 採用しなかった候補・注意\n")
                for c, n in skipped:
                    f.write(f"- {c}: {n}\n")


if __name__ == "__main__":
    main()

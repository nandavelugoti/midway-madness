#!/usr/bin/env python3
"""Update all Dota 2 "Midway of Madness" (dark_carnival) data and icons in one step.

Usage:
    python3 scripts/update_data.py              # sync GameTracking-Dota2, extract, rebuild data.json & icons, remove gt/
    python3 scripts/update_data.py --keep-gt    # keep the sparse gt/ checkout afterwards
    python3 scripts/update_data.py --skip-sync  # reuse existing gt/ without running git clone/pull
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GT_DIR = REPO / "gt"
ICONS = REPO / "icons"

GT_REPO_URL = "https://github.com/SteamDatabase/GameTracking-Dota2.git"
SPARSE_PATHS = [
    "/game/dota_addons/dark_carnival/scripts/",
    "/game/dota_addons/dark_carnival/addoninfo.txt",
    "/game/dota_addons/dark_carnival/resource/addon_english.txt",
    "/game/dota_addons/dark_carnival/resource/localization/vdata/*english*",
    "/game/dota/pak01_dir/scripts/dark_carnival_*",
    "/game/dota/pak01_dir/scripts/events/dark_carnival/",
    "/game/dota/pak01_dir/resource/localization/dark_carnival_game_mode_english.txt",
    "/game/dota/pak01_dir/resource/localization/abilities_english.txt",
    "/game/dota/pak01_dir/scripts/npc/items.txt",
    "/game/dota/pak01_dir/scripts/npc/dark_carnival_addon_copy/",
]

CDN = "https://cdn.cloudflare.steamstatic.com/apps/dota2/images/dota_react/"
BALAGAN_BASE = "https://raw.githubusercontent.com/step1ight/balagan-guide/main/dist"
FANDOM_API = "https://dota2.fandom.com/api.php"

STAT = {
    "str": "Strength", "agi": "Agility", "int": "Intelligence", "all": "All Attributes",
    "damage": "Damage", "attack": "Attack Speed", "move_speed": "Movement Speed",
    "armor": "Armor", "health": "Health", "mana": "Mana", "hp_regen": "Health Regen",
    "mana_regen": "Mana Regen", "restoration_amp": "Restoration Amp",
    "spell_amp": "Spell Amplification", "evasion": "Evasion", "spell_resist": "Magic Resistance",
    "lifesteal": "Lifesteal", "selected_attrib": "Primary Attribute", "cast_range": "Cast Range",
    "attack_range": "Attack Range", "base_attack_time": "Base Attack Time",
    "manacost": "Mana Cost Reduction",
}


# ---------------------------------------------------------------- KV1 parser
def kv1_tokens(text):
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif c in "{}":
            yield c
            i += 1
        elif c == '"':
            j, buf = i + 1, []
            while j < n and text[j] != '"':
                if text[j] == "\\" and j + 1 < n:
                    buf.append({"n": "\n", "t": "\t", "\\": "\\", '"': '"'}.get(text[j + 1], "\\" + text[j + 1]))
                    j += 2
                else:
                    buf.append(text[j])
                    j += 1
            yield ("s", "".join(buf))
            i = j + 1
        elif c == "[":
            j = text.find("]", i)
            i = n if j < 0 else j + 1
        else:
            m = re.compile(r'[^\s{}"]+').match(text, i)
            yield ("s", m.group(0))
            i = m.end()


class _Multi(list):
    _multi = True


def kv1_add(d, k, v):
    if k in d:
        if not isinstance(d[k], list) or not getattr(d[k], "_multi", False):
            d[k] = _Multi([d[k]])
        d[k].append(v)
    else:
        d[k] = v


def kv1_parse(text):
    toks = list(kv1_tokens(text))
    pos = 0

    def obj():
        nonlocal pos
        d = {}
        while pos < len(toks):
            t = toks[pos]
            if t == "}":
                pos += 1
                return d
            if t == "{":
                pos += 1
                continue
            key = t[1]
            pos += 1
            if pos >= len(toks):
                break
            v = toks[pos]
            if v == "{":
                pos += 1
                kv1_add(d, key, obj())
            elif v == "}":
                kv1_add(d, key, "")
            else:
                pos += 1
                kv1_add(d, key, v[1])
        return d

    return obj()


# ---------------------------------------------------------------- KV3 parser
class KV3:
    def __init__(self, text):
        self.t = re.sub(r"^\s*<!--.*?-->", "", text, count=1, flags=re.S)
        self.i = 0

    def ws(self):
        t = self.t
        while self.i < len(t):
            if t[self.i] in " \t\r\n,":
                self.i += 1
            elif t.startswith("//", self.i):
                j = t.find("\n", self.i)
                self.i = len(t) if j < 0 else j
            elif t.startswith("/*", self.i):
                j = t.find("*/", self.i)
                self.i = len(t) if j < 0 else j + 2
            else:
                break

    def string(self):
        t = self.t
        if t.startswith('"""', self.i):
            j = t.find('"""', self.i + 3)
            s = t[self.i + 3 : j]
            self.i = j + 3
            return s.strip("\r\n")
        j, buf = self.i + 1, []
        while t[j] != '"':
            if t[j] == "\\":
                buf.append({"n": "\n", "t": "\t"}.get(t[j + 1], t[j + 1]))
                j += 2
            else:
                buf.append(t[j])
                j += 1
        self.i = j + 1
        return "".join(buf)

    def ident(self):
        m = re.compile(r"[A-Za-z0-9_.+\-$@|]+").match(self.t, self.i)
        if not m:
            raise ValueError(f"bad token at {self.i}: {self.t[self.i:self.i+40]!r}")
        self.i = m.end()
        return m.group(0)

    def value(self):
        self.ws()
        c = self.t[self.i]
        if c == "{":
            self.i += 1
            d = {}
            while True:
                self.ws()
                if self.t[self.i] == "}":
                    self.i += 1
                    return d
                k = self.string() if self.t[self.i] == '"' else self.ident()
                self.ws()
                assert self.t[self.i] == "=", self.t[self.i : self.i + 40]
                self.i += 1
                d[k] = self.value()
        if c == "[":
            self.i += 1
            a = []
            while True:
                self.ws()
                if self.t[self.i] == "]":
                    self.i += 1
                    return a
                a.append(self.value())
        if c == '"':
            return self.string()
        if c == "#" and self.t[self.i + 1] == "[":
            j = self.t.find("]", self.i)
            s = self.t[self.i + 2 : j].split()
            self.i = j + 1
            return {"$binary": "".join(s)}
        tok = self.ident()
        if self.t[self.i : self.i + 1] == ":":
            self.i += 1
            v = self.value()
            return v if tok in ("resource_name", "resource", "soundevent", "panorama", "subclass") else {"$type": tok, "value": v}
        if tok == "true":
            return True
        if tok == "false":
            return False
        if tok == "null":
            return None
        try:
            return int(tok)
        except ValueError:
            try:
                return float(tok)
            except ValueError:
                return tok


# ---------------------------------------------------------------- Step 1: Git sync
def run(cmd, cwd=None):
    subprocess.run(cmd, cwd=cwd, check=True)


def sync_gametracking():
    if (GT_DIR / ".git").exists():
        print("Updating existing GameTracking-Dota2 checkout...")
        run(["git", "pull", "--ff-only"], cwd=GT_DIR)
    else:
        print("Sparse-cloning GameTracking-Dota2...")
        if GT_DIR.exists():
            shutil.rmtree(GT_DIR)
        run(["git", "clone", "--depth", "1", "--filter=blob:none", "--no-checkout", GT_REPO_URL, str(GT_DIR)])
        run(["git", "sparse-checkout", "init", "--no-cone"], cwd=GT_DIR)
        run(["git", "sparse-checkout", "set", *SPARSE_PATHS], cwd=GT_DIR)
        run(["git", "checkout"], cwd=GT_DIR)


# ---------------------------------------------------------------- Step 2: Extract raw JSON
def extract_raw():
    out = {
        "_meta": {
            "event": "Midway of Madness",
            "internal_name": "dark_carnival",
            "source": "https://github.com/SteamDatabase/GameTracking-Dota2",
        },
        "files": {},
    }
    errors = []
    skip_raw = {
        "game/dota/pak01_dir/scripts/npc/items.txt",
        "game/dota/pak01_dir/resource/localization/abilities_english.txt",
    }
    for p in sorted(GT_DIR.joinpath("game").rglob("*")):
        if not p.is_file():
            continue
        rel = str(p.relative_to(GT_DIR))
        if rel in skip_raw:
            continue
        text = p.read_text(encoding="utf-8-sig", errors="replace")
        try:
            if p.suffix == ".vdata":
                data = KV3(text).value()
            elif p.suffix == ".lua":
                data = {"$lua": text}
            elif p.suffix in (".txt", ".gameevents"):
                data = kv1_parse(text)
            else:
                data = {"$raw": text}
        except Exception as e:
            errors.append(f"{rel}: {e}")
            data = {"$raw": text, "$parse_error": str(e)}
        out["files"][rel] = data

    dst = REPO / "midway_of_madness_raw.json"
    dst.write_text(json.dumps(out, indent=1, ensure_ascii=False))
    print(f"Extracted {len(out['files'])} event files -> {dst.name} ({dst.stat().st_size / 1e6:.1f} MB)")
    for e in errors:
        print("PARSE ERROR:", e, file=sys.stderr)
    return out["files"]


# ---------------------------------------------------------------- Step 3: Build data.json + icons
def deep_merge(a, b):
    for k, v in b.items():
        if isinstance(v, dict) and isinstance(a.get(k), dict):
            deep_merge(a[k], v)
        elif isinstance(v, dict) and isinstance(a.get(k), str):
            a[k] = deep_merge({"value": a[k]}, v)
        else:
            a[k] = v
    return a


def pretty(item_id):
    s = re.sub(r"^item_(dc_|dark_carnival_relic_)?", "", item_id)
    return s.replace("_", " ").title()


def clean(text):
    if not text:
        return ""
    text = re.sub(r"\s*<h1[^>]*>\s*", "\n\n", text, flags=re.I)
    text = re.sub(r"\s*</h1>\s*", "\n", text, flags=re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n[ \t]+", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def existing_icon(key):
    for ext in (".webp", ".png"):
        p = ICONS / f"{key}{ext}"
        if p.exists():
            return p.name if p.stat().st_size > 0 else ""
    return None


def fetch_icon(key, paths):
    ex = existing_icon(key)
    if ex is not None:
        return key, ex or None
    for p in paths:
        try:
            url = p if p.startswith("http") else CDN + p
            req = urllib.request.Request(url, headers={"User-Agent": "dota-mod-event/1.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = r.read()
            if len(data) > 200 and data[:4] in (b"\x89PNG", b"\xff\xd8\xff\xe0", b"\xff\xd8\xff\xe1", b"RIFF", b"GIF8"):
                ext = ".webp" if data[:4] == b"RIFF" else ".png"
                dst = ICONS / f"{key}{ext}"
                dst.write_bytes(data)
                return key, dst.name
        except Exception:
            pass
    return key, None


def fandom_urls(titles):
    urls = {}
    titles = list(titles)
    for i in range(0, len(titles), 50):
        q = urllib.parse.urlencode({
            "action": "query", "prop": "imageinfo", "iiprop": "url",
            "format": "json", "titles": "|".join(titles[i : i + 50]),
        })
        try:
            with urllib.request.urlopen(urllib.request.Request(f"{FANDOM_API}?{q}", headers={"User-Agent": "curl/8"}), timeout=20) as r:
                res = json.load(r)["query"]
        except Exception as e:
            print("fandom lookup failed:", e)
            continue
        norm = {n["to"]: n["from"] for n in res.get("normalized", [])}
        for p in res.get("pages", {}).values():
            if p.get("imageinfo"):
                urls[norm.get(p["title"], p["title"])] = p["imageinfo"][0]["url"]
    return urls


def build_site_data(files):
    tokens = {}
    base_loc_path = GT_DIR / "game" / "dota" / "pak01_dir" / "resource" / "localization" / "abilities_english.txt"
    if base_loc_path.exists():
        base_loc = kv1_parse(base_loc_path.read_text(encoding="utf-8-sig", errors="replace"))
        if isinstance(base_loc.get("lang"), dict):
            tokens.update({kk.lower(): vv for kk, vv in base_loc["lang"].get("Tokens", {}).items() if isinstance(vv, str)})

    for k, v in files.items():
        if k.endswith("english.txt") and isinstance(v.get("lang"), dict):
            tokens.update({kk.lower(): vv for kk, vv in v["lang"].get("Tokens", {}).items() if isinstance(vv, str)})

    items = {}
    base_items_path = GT_DIR / "game" / "dota" / "pak01_dir" / "scripts" / "npc" / "items.txt"
    if base_items_path.exists():
        base_kv = kv1_parse(base_items_path.read_text(encoding="utf-8-sig", errors="replace"))
        for ik, iv in (base_kv.get("DOTAAbilities") or {}).items():
            if isinstance(iv, dict):
                items[ik] = iv

    for k, v in files.items():
        if "/scripts/npc/npc_items" in k and isinstance(v.get("DOTAAbilities"), dict):
            for ik, iv in v["DOTAAbilities"].items():
                if isinstance(iv, dict):
                    deep_merge(items.setdefault(ik, {}), json.loads(json.dumps(iv)))

    def item_name(item_id):
        return tokens.get(f"dota_tooltip_ability_{item_id}".lower()) or pretty(item_id)

    def describe(item_id, values):
        base = f"dota_tooltip_ability_{item_id}".lower()
        desc = clean(tokens.get(base + "_description", ""))
        flat = {k.lower(): (v.get("value") if isinstance(v, dict) else v) for k, v in values.items()}
        desc = re.sub(r"%(\w+)%%?", lambda m: str(flat.get(m.group(1).lower(), m.group(0))), desc).replace("%%", "%")
        stats = []
        for k, v in flat.items():
            label = tokens.get(f"{base}_{k}")
            if label and v is not None and str(v) not in ("0", "0.0"):
                label = clean(label)
                pct = label.startswith("%")
                label = re.sub(r"\$(\w+)", lambda m: STAT.get(m.group(1), m.group(1).replace("_", " ").title()), label.lstrip("%+"))
                stats.append(f"+{v}{'%' if pct else ''} {label}")
        return desc, stats

    recipes = {}
    for k, v in items.items():
        if k.startswith("item_recipe_") and v.get("IsObsolete") != "1" and v.get("ItemResult") and isinstance(v.get("ItemRequirements"), dict):
            routes = [[c.rstrip("*") for c in r.split(";") if c] for r in v["ItemRequirements"].values() if isinstance(r, str)]
            if routes:
                recipes[v["ItemResult"]] = {"scroll": int(v.get("ItemCost", 0) or 0), "routes": routes}

    pool_file = files["game/dota/pak01_dir/scripts/dark_carnival_game_mode_item_pool.vdata"]
    heroes = []
    used = set()
    for key, h in pool_file.items():
        if not isinstance(h, dict):
            continue
        pools = {}
        for pk, label in (("m_Antiques", "antiques"), ("m_Items", "items"), ("m_Souvenirs", "souvenirs"), ("m_FlexSouvenirPool", "flex_souvenirs")):
            pools[label] = (h.get(pk) or {}).get("m_vecItemNames", [])
            used.update(pools[label])
        hid = h.get("m_sHeroName", key)
        heroes.append({"id": hid, "name": tokens.get(hid.lower()) or pretty(hid.replace("npc_dota_hero_", "")), **pools})
    heroes.sort(key=lambda x: x["name"])

    active = {a for h in heroes for a in h["antiques"]}
    stack = list(active)
    while stack:
        for route in (recipes.get(stack.pop()) or {}).get("routes", []):
            for c in route:
                if c not in active and items.get(c, {}).get("IsAntique") == "1":
                    active.add(c)
                    stack.append(c)

    needed = set(used) | set(active)
    stack = list(needed)
    while stack:
        cur = stack.pop()
        for route in (recipes.get(cur) or {}).get("routes", []):
            for c in route:
                if c not in needed:
                    needed.add(c)
                    stack.append(c)

    custom_set = set((files["game/dota_addons/dark_carnival/scripts/npc/npc_items_custom.txt"].get("DOTAAbilities") or {}).keys())
    out_items = {}
    for iid in sorted(needed):
        iv = items.get(iid, {})
        av = iv.get("AbilityValues") if isinstance(iv.get("AbilityValues"), dict) else {}
        desc, stats = describe(iid, av)
        out_items[iid] = {
            "name": item_name(iid),
            "cost": int(iv["ItemCost"]) if str(iv.get("ItemCost", "")).isdigit() else None,
            "antique": iid in active,
            "relic": iid.startswith("item_dark_carnival_relic_"),
            "custom": iid in custom_set,
            "desc": desc,
            "stats": stats,
            "lore": clean(tokens.get(f"dota_tooltip_ability_{iid}_lore".lower(), "")),
            "recipe": recipes.get(iid),
        }

    for iid, v in out_items.items():
        v["builds_into"] = sorted({r for r in out_items if any(iid in route for route in (recipes.get(r) or {}).get("routes", []))})

    # Icons
    ICONS.mkdir(parents=True, exist_ok=True)

    def candidates(iid):
        iv = items.get(iid, {})
        tex = iv.get("AbilityTextureName", "") or ""
        linked = iv.get("DarkCarnivalTomeLinkedAbility", "") or ""
        names = []
        for raw in (tex.split("/")[-1], linked, iid):
            if not raw:
                continue
            for s in (raw, re.sub(r"^item_", "", raw), re.sub(r"^(item_)?(dc_|dark_carnival_relic_)", "", raw)):
                if s and s not in names:
                    names.append(s)
        if iid.startswith("item_recipe_") and "recipe" not in names:
            names.append("recipe")
        return [f"items/{n}.png" for n in names] + [f"abilities/{n}.png" for n in names]

    jobs = {iid: candidates(iid) for iid in out_items}

    missing_before_balagan = [iid for iid in jobs if existing_icon(iid) is None]
    if missing_before_balagan:
        try:
            req = urllib.request.Request(f"{BALAGAN_BASE}/index.html", headers={"User-Agent": "dota-mod-event/1.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                html = r.read().decode("utf-8", errors="replace")
            m = re.search(r'<script id="images" type="application/json">(.*?)</script>', html, re.S)
            bmap = json.loads(m.group(1)) if m else {}
            for iid in missing_before_balagan:
                no_item = re.sub(r"^item_", "", iid)
                short = re.sub(r"^item_(dc_)?", "", iid)
                rel = bmap.get(f"s:{iid}") or bmap.get(f"i:{no_item}") or bmap.get(f"i:{short}")
                if rel:
                    if out_items[iid]["relic"] or out_items[iid]["antique"]:
                        jobs[iid] = [BALAGAN_BASE + rel] + jobs[iid]
                    else:
                        jobs[iid] = jobs[iid] + [BALAGAN_BASE + rel]
        except Exception as e:
            print("balagan lookup failed:", e)

    hero_names = {h["name"] for h in heroes} | {"Axe"}
    pending = [iid for iid in jobs if existing_icon(iid) is None and out_items[iid]["name"] not in hero_names]
    if pending:
        ftitle = {iid: "File:" + re.sub(r"\*$", "", out_items[iid]["name"]) + " icon.png" for iid in pending}
        furls = fandom_urls(set(ftitle.values()))
        for iid in pending:
            if ftitle[iid] in furls:
                jobs[iid] = jobs[iid] + [furls[ftitle[iid]]]

    jobs.update({h["id"]: [f"heroes/{h['id'].replace('npc_dota_hero_', '')}.png"] for h in heroes})
    jobs["recipe"] = ["items/recipe.png"]

    with ThreadPoolExecutor(16) as ex:
        found = dict(ex.map(lambda kv: fetch_icon(*kv), jobs.items()))

    used_files = {"recipe.png"}
    for iid, v in out_items.items():
        v["icon"] = f"icons/{found[iid]}" if found[iid] else None
        if found[iid]:
            used_files.add(found[iid])
    for h in heroes:
        h["icon"] = f"icons/{found[h['id']]}" if found[h["id"]] else None
        if found[h["id"]]:
            used_files.add(found[h["id"]])

    # Prune any stale/unused icon files
    removed = 0
    for p in ICONS.iterdir():
        if p.is_file() and p.name not in used_files:
            p.unlink()
            removed += 1

    dst = REPO / "data.json"
    dst.write_text(json.dumps({"heroes": heroes, "items": out_items}, ensure_ascii=False))
    miss = lambda pred: sum(1 for v in out_items.values() if pred(v) and not v["icon"])
    print(f"Built {dst.name}: {len(heroes)} heroes, {len(out_items)} items, {len(recipes)} recipes")
    print(
        f"Icons: heroes {sum(bool(h['icon']) for h in heroes)}/{len(heroes)}, "
        f"antiques missing {miss(lambda v: v['antique'])}, "
        f"souvenirs missing {miss(lambda v: v['relic'])}, "
        f"other missing {miss(lambda v: not v['antique'] and not v['relic'])}"
        + (f" (pruned {removed} unused)" if removed else "")
    )


def main():
    ap = argparse.ArgumentParser(description="Sync Dota 2 Midway of Madness data and rebuild data.json + icons.")
    ap.add_argument("--keep-gt", action="store_true", help="Keep the gt/ GameTracking-Dota2 checkout after building")
    ap.add_argument("--skip-sync", action="store_true", help="Skip git clone/pull and reuse existing gt/ checkout")
    args = ap.parse_args()

    if not args.skip_sync:
        sync_gametracking()
    elif not GT_DIR.exists():
        sys.exit("Error: --skip-sync passed but gt/ does not exist.")

    files = extract_raw()
    build_site_data(files)

    if not args.keep_gt and GT_DIR.exists():
        shutil.rmtree(GT_DIR)
        print("Cleaned up gt/")


if __name__ == "__main__":
    main()

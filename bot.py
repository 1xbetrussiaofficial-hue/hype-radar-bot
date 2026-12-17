"""HypeRadarBot v2 : Trend Copycatting.
Repère les tokens Pump.fun qui explosent (volume élevé, moins de 12 h) et propose 3 déclinaisons."""
import asyncio
import html
import json
import os
import re
import sys
import time

import requests

sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)

# ---------- Configuration ----------
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
CHAT_ID = str(os.environ.get("TELEGRAM_CHAT_ID", ""))
GROQ_API_KEY = os.environ.get("GROQ_API_KEY")
GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL = "openai/gpt-oss-120b"
TG_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; HypeRadar/2.0)"}

# --- Réglages de la stratégie (modifie ces chiffres) ---
MAX_AGE_HOURS = 12            # token créé il y a moins de 12 h
MIN_VOLUME = 100_000          # volume 24 h minimum ($). Monte pour être plus sélectif.
MIN_MCAP = 20_000             # capitalisation minimum ($) : évite les tokens morts
MAX_MCAP = 3_000_000          # capitalisation maximum ($) : « modérée », pas déjà énorme
LISTEN_SECONDS = 90           # écoute entre deux analyses
RUN_SECONDS = 9 * 60          # durée d'un passage complet (GitHub lance le bot moins souvent que prévu)
HEARTBEAT_HOURS = 6           # message de bilan toutes les 6 h
EARLY_VOL1 = 25_000           # signal précoce : volume de la dernière heure ($)
EARLY_MAX_AGE_H = 6           # le signal précoce ne vaut que pour les tokens très jeunes
EARLY_MIN_TXNS = 250          # et seulement s'il y a beaucoup de transactions
EARLY_MIN_RATIO = 1.15        # achats / ventes minimum (plus d'acheteurs que de vendeurs)
EARLY_MAX_MCAP = 1_500_000
DEDUP_HOURS = 3               # un seul token par sujet toutes les 3 h (évite 5 alertes sur le même mème)
MAX_ALERTS = 2                # alertes max par passage
ALERT_TTL = 24 * 3600         # on ne reparle pas du même token avant 24 h
TRACK_TTL = MAX_AGE_HOURS * 3600
STATE_FILE = "seen.json"


# ---------- Mémoire ----------
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = {}
    now = time.time()
    return {
        # tokens entendus : {mint: [heure_de_création, nom, ticker]}
        "tracked": {m: v for m, v in (data.get("_tracked") or {}).items()
                    if isinstance(v, list) and now - v[0] < TRACK_TTL},
        # tokens déjà signalés : {mint: heure}
        "alerted": {m: t for m, t in (data.get("_alerted") or {}).items() if now - t < ALERT_TTL},
        # noms déjà signalés : [[heure, nom], ...]
        "names": [n for n in (data.get("_names") or []) if now - n[0] < DEDUP_HOURS * 3600],
        "hb": data.get("_hb") or {"last": 0, "heard": 0, "runs": 0, "best": [0, 0, ""], "best1": [0, 0, ""]},
    }


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"_tracked": state["tracked"], "_alerted": state["alerted"], "_names": state["names"], "_hb": state["hb"]}, f)


# ---------- Source 1 : écoute des nouveaux tokens Pump.fun (PumpPortal, gratuit) ----------
async def listen(seconds):
    """Écoute les créations de tokens. Si la connexion tombe, on se reconnecte jusqu'à la fin du temps."""
    import websockets
    found = []
    end = time.time() + seconds
    drops = 0
    while time.time() < end - 3:
        try:
            async with websockets.connect("wss://pumpportal.fun/api/data", open_timeout=15,
                                          ping_interval=15, ping_timeout=15) as ws:
                await ws.send(json.dumps({"method": "subscribeNewToken"}))
                while time.time() < end:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=max(1, end - time.time()))
                    except asyncio.TimeoutError:
                        break
                    try:
                        d = json.loads(raw)
                    except ValueError:
                        continue
                    if d.get("mint") and d.get("name"):
                        found.append((d["mint"], str(d["name"])[:40], str(d.get("symbol", ""))[:12]))
        except Exception as e:
            drops += 1
            print(f"⚠️ Connexion PumpPortal coupée ({e}), reconnexion...")
            await asyncio.sleep(2)
    if drops:
        print(f"ℹ️ {drops} reconnexion(s) pendant l'écoute.")
    return found


def discover_extra():
    """2e source : tokens Solana que DexScreener met en avant (profils et boosts). Indépendant de l'écoute."""
    mints = set()
    for path in ("token-profiles/latest/v1", "token-boosts/latest/v1", "token-boosts/top/v1"):
        try:
            res = requests.get(f"https://api.dexscreener.com/{path}", headers=HEADERS, timeout=15)
            if res.status_code == 200:
                for it in res.json() or []:
                    if it.get("chainId") == "solana" and it.get("tokenAddress"):
                        mints.add(it["tokenAddress"])
        except Exception as e:
            print(f"⚠️ DexScreener {path} : {e}")
    return mints


# ---------- Source 2 : stats réelles via DexScreener (gratuit) ----------
def dex_stats(mints):
    """Renvoie {mint: {vol, mc, name, symbol, created_ms}} pour les adresses données."""
    out = {}
    asked = set(mints)
    for i in range(0, len(mints), 30):
        try:
            res = requests.get("https://api.dexscreener.com/tokens/v1/solana/" + ",".join(mints[i:i + 30]),
                               headers=HEADERS, timeout=15)
            if res.status_code != 200:
                print(f"⚠️ DexScreener a répondu {res.status_code}")
                continue
            for p in res.json() or []:
                base = p.get("baseToken", {})
                m = base.get("address")
                if m not in asked:      # pair où notre token est « quote » : on ignore
                    continue
                vol = float((p.get("volume") or {}).get("h24") or 0)
                tx1 = (p.get("txns") or {}).get("h1") or {}
                if m and (m not in out or vol > out[m]["vol"]):
                    out[m] = {"vol": vol, "mc": float(p.get("marketCap") or p.get("fdv") or 0),
                              "vol1": float((p.get("volume") or {}).get("h1") or 0),
                              "buys1": int(tx1.get("buys") or 0), "sells1": int(tx1.get("sells") or 0),
                              "chg1": float((p.get("priceChange") or {}).get("h1") or 0),
                              "name": base.get("name", ""), "symbol": base.get("symbol", ""),
                              "created_ms": p.get("pairCreatedAt") or 0}
        except Exception as e:
            print(f"⚠️ Erreur DexScreener : {e}")
    return out


def get_description(mint):
    """Description du token (best effort : l'API de Pump.fun peut être bloquée)."""
    try:
        res = requests.get(f"https://frontend-api-v3.pump.fun/coins/{mint}", headers=HEADERS, timeout=10)
        if res.status_code == 200:
            return str(res.json().get("description") or "")[:300]
    except Exception:
        pass
    return ""


# ---------- Vérification on-chain : combien de tokens similaires ? ----------
STOP = {"the", "and", "coin", "token", "inu", "sol", "solana", "pump", "meme", "of", "to", "in", "on", "my",
        "new", "official", "baby", "super", "king"}


def words(text):
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) >= 3 and w not in STOP}


def count_similar(name, symbol, mint):
    """Nombre de tokens Solana récents (7 j) partageant le mot-clé principal du token original."""
    keys = words(name) | words(symbol)
    if not keys:
        return 0
    found = set()
    for q in sorted(keys, key=len, reverse=True)[:2]:
        try:
            res = requests.get("https://api.dexscreener.com/latest/dex/search", params={"q": q},
                               headers=HEADERS, timeout=10)
            if res.status_code != 200:
                continue
            for p in res.json().get("pairs") or []:
                base = p.get("baseToken", {})
                addr = base.get("address")
                age = time.time() * 1000 - (p.get("pairCreatedAt") or 0)
                if (p.get("chainId") == "solana" and addr and addr != mint and age < 7 * 86400000
                        and (words(base.get("name", "")) | words(base.get("symbol", ""))) & keys):
                    found.add(addr)
        except Exception as e:
            print(f"⚠️ Recherche tokens similaires : {e}")
    return len(found)


# ---------- IA : concept + 3 copycats ----------
SYSTEM_PROMPT = """Tu aides à créer des memecoins « copycat » sur Pump.fun. On te donne un token qui explose.
Réponds UNIQUEMENT avec un JSON :
{"concept": "...", "copycats": [{"name": "...", "ticker": "..."}, {...}, {...}], "image_prompt": "..."}

- "concept" : en FRANÇAIS, 1 phrase courte qui explique le mème du token original (de quoi ça parle, pourquoi c'est drôle).
- "copycats" : EXACTEMENT 3 idées. Chaque nom = le concept de base + UN mot-clé viral différent
  (ex : Heartbeat Cat, Heartbeat Dog, Heartbeat Pepe). Nom de 32 caractères max, en anglais.
  Ticker : court, 3 à 6 lettres/chiffres MAJUSCULES, sans le $, différent du ticker original, différent entre les 3 idées.
- "image_prompt" : en ANGLAIS, un prompt d'image (style DALL-E) qui reprend l'esthétique du token original
  mais avec la variante de la première idée. Logo carré, fond uni, style sticker/cartoon, couleurs vives.
  Interdit : visage de vraie personne, logo de marque, texte dans l'image.
Pas de promesse de gain. Pas de contenu haineux ni sur des tragédies."""


def ask_ai(name, symbol, description):
    user = f"Token original : {name} (${symbol})\nDescription : {description or '(aucune)'}"
    try:
        res = requests.post(GROQ_API_URL,
                            headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
                            json={"model": GROQ_MODEL, "temperature": 0.7,
                                  "response_format": {"type": "json_object"},
                                  "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                                               {"role": "user", "content": user}]}, timeout=40)
        if res.status_code != 200:
            print(f"⚠️ Groq a répondu {res.status_code} : {res.text[:150]}")
            return None
        data = json.loads(res.json()["choices"][0]["message"]["content"])
        ideas = []
        for c in (data.get("copycats") or [])[:3]:
            n = str(c.get("name", "")).strip()[:32]
            t = re.sub(r"[^A-Z0-9]", "", str(c.get("ticker", "")).upper())[:8]
            if n and len(t) >= 2:
                ideas.append((n, t))
        if len(ideas) < 3:
            return None
        return {"concept": str(data.get("concept", "")).strip()[:300] or "Concept non identifié.",
                "ideas": ideas, "image_prompt": str(data.get("image_prompt", "")).strip()[:500]}
    except Exception as e:
        print(f"⚠️ Erreur Groq : {e}")
        return None


# ---------- Telegram ----------
def send_text(text):
    try:
        res = requests.post(f"{TG_API}/sendMessage",
                            json={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
                                  "link_preview_options": {"is_disabled": True}}, timeout=20)
        if not res.json().get("ok"):
            print(f"⚠️ Telegram : {res.text[:200]}")
    except Exception as e:
        print(f"⚠️ Erreur Telegram : {e}")


def classify(s, age_h):
    """Renvoie le type de signal : explosion, momentum précoce, ou None."""
    if age_h > MAX_AGE_HOURS or not (MIN_MCAP <= s["mc"] <= MAX_MCAP):
        return None
    if s["vol"] >= MIN_VOLUME:
        return "🔥 Explosion"
    txns = s["buys1"] + s["sells1"]
    ratio = s["buys1"] / max(s["sells1"], 1)
    if (age_h <= EARLY_MAX_AGE_H and s["vol1"] >= EARLY_VOL1 and txns >= EARLY_MIN_TXNS
            and ratio >= EARLY_MIN_RATIO and s["mc"] <= EARLY_MAX_MCAP):
        return "⚡ Momentum précoce (token encore jeune, achats en hausse)"
    return None


def build_message(mint, st, age_h, ai, similar, signal=""):
    e = html.escape
    lines = [
        "🚀 <b>TENDANCE DÉTECTÉE (Copycat Opportunity)</b> 🚀",
        f"<b>Token Original :</b> {e(st['name'])} (${e(st['symbol'])}) | Créé il y a {age_h:.1f} heures",
        f"<b>Stats actuelles :</b> Vol 24h : ${st['vol']:,.0f} | MC : ${st['mc']:,.0f}",
        f"<b>Dernière heure :</b> Vol ${st['vol1']:,.0f} | Achats/Ventes : {st['buys1']}/{st['sells1']} | Prix {st['chg1']:+.0f}%",
        f"<b>Signal :</b> {signal}",
        f"<b>Concept :</b> {e(ai['concept'])}",
        "",
        "💡 <b>Idées de Copycat :</b>",
    ]
    for i, (n, t) in enumerate(ai["ideas"], 1):
        lines.append(f"{i}. <b>Nom :</b> {e(n)} | <b>Ticker :</b> ${e(t)}")
    lines.append(f"🖼️ <b>Prompt Image :</b> <code>{e(ai['image_prompt'])}</code>")
    lines += ["", "🛑 <b>On-chain check :</b>",
              f"• {similar} token(s) similaire(s) trouvé(s) sur Solana (7 derniers jours)."]
    if similar > 5:
        lines.append("⚠️ Attention, la tendance est peut-être déjà saturée.")
    elif similar < 3:
        lines.append("✅ Terrain encore libre, fonce !")
    else:
        lines.append("🟡 Zone intermédiaire : il reste de la place, mais ça se remplit.")
    lines += ["", f"<code>{mint}</code>",
              f"<a href=\"https://pump.fun/coin/{mint}\">Pump.fun</a> · "
              f"<a href=\"https://dexscreener.com/solana/{mint}\">DexScreener</a>"]
    return "\n".join(lines)


# ---------- Programme principal ----------
def explain(s, age_h):
    """Pourquoi un token n'a pas déclenché d'alerte (pour le journal)."""
    why = []
    if age_h > MAX_AGE_HOURS:
        why.append(f"trop vieux ({age_h:.0f} h)")
    if not (MIN_MCAP <= s["mc"] <= MAX_MCAP):
        why.append(f"MC hors limites (${s['mc']:,.0f})")
    if age_h > EARLY_MAX_AGE_H:
        why.append(f"signal précoce : > {EARLY_MAX_AGE_H} h")
    if s["buys1"] + s["sells1"] < EARLY_MIN_TXNS:
        why.append(f"{s['buys1'] + s['sells1']} transactions")
    if s["buys1"] / max(s["sells1"], 1) < EARLY_MIN_RATIO:
        why.append(f"achats/ventes {s['buys1']}/{s['sells1']}")
    return ", ".join(why) or "ok"


def cycle(state, listen_secs, first):
    now = time.time()

    # 1) On écoute les nouveaux tokens et on les ajoute à la liste de suivi
    heard = asyncio.run(listen(listen_secs))
    for mint, name, symbol in heard:
        state["tracked"].setdefault(mint, [now, name, symbol])
    print(f"👂 {len(heard)} nouveau(x) token(s) entendu(s), {len(state['tracked'])} suivi(s).")

    # 1 bis) 2e source : tokens mis en avant par DexScreener (gardés seulement s'ils ont moins de 12 h)
    extra = [m for m in discover_extra() if m not in state["tracked"]] if first else []
    extra_stats = dex_stats(extra) if extra else {}
    added = 0
    for m, v in extra_stats.items():
        if v["created_ms"] and now - v["created_ms"] / 1000 < TRACK_TTL:
            state["tracked"][m] = [v["created_ms"] / 1000, v["name"], v["symbol"]]
            added += 1
    if first:
        print(f"🧭 Source DexScreener : {len(extra)} token(s) mis en avant, {added} de moins de {MAX_AGE_HOURS} h ajouté(s).")

    # 2) On récupère leurs stats réelles sur DexScreener
    stats = dex_stats(list(state["tracked"].keys()))
    print(f"📊 Stats obtenues pour {len(stats)} token(s).")

    top = sorted(((v["vol"], v["mc"], v["name"]) for v in stats.values()), reverse=True)[:3]
    for vol, mc, nm in top:
        print(f"   📈 Plus gros volume vu : {nm} | vol ${vol:,.0f} | MC ${mc:,.0f}")
    for mint, v in sorted(((m, v) for m, v in stats.items() if m in state["tracked"]),
                          key=lambda x: -x[1]["vol1"])[:3]:
        age = (now - state["tracked"][mint][0]) / 3600
        print(f"   🔬 1 h : {v['name']} | vol1h ${v['vol1']:,.0f} | âge {age:.1f} h | verdict : {classify(v, age) or explain(v, age)}")

    # Bilan de vie : toutes les 6 h, un message dit ce que le bot a vu, même sans alerte
    hb = state["hb"]
    hb["runs"] += 1
    hb["heard"] += len(heard)
    for v in stats.values():
        if v["vol"] > hb["best"][0]:
            hb["best"] = [v["vol"], v["mc"], v["name"]]
        if v["vol1"] > hb["best1"][0]:
            hb["best1"] = [v["vol1"], v["mc"], v["name"]]
    if now - hb["last"] > HEARTBEAT_HOURS * 3600:
        if hb["last"]:
            send_text(
                f"📡 <b>Bilan du bot (dernières {HEARTBEAT_HOURS} h)</b>\n"
                f"• {hb['runs']} passages, {hb['heard']} nouveaux tokens entendus.\n"
                f"• Plus gros volume 24 h vu : {html.escape(hb['best'][2])} | ${hb['best'][0]:,.0f} (MC ${hb['best'][1]:,.0f})\n"
                f"• Plus gros volume sur 1 h vu : {html.escape(hb['best1'][2])} | ${hb['best1'][0]:,.0f}\n"
                f"• Seuils actuels : volume 24 h ≥ ${MIN_VOLUME:,.0f}, ou volume 1 h ≥ ${EARLY_VOL1:,.0f}.\n"
                "Si ces chiffres restent loin des seuils, aucune alerte ne sortira : on les baisse.")
        state["hb"] = {"last": now, "heard": 0, "runs": 0, "best": [0, 0, ""], "best1": [0, 0, ""]}

    # 3) On abandonne les tokens sans avenir (plus de 3 h et volume faible) pour garder la liste légère
    for mint in list(state["tracked"]):
        created = state["tracked"][mint][0]
        s = stats.get(mint)
        if now - created > 3 * 3600 and (not s or s["vol"] < 20_000):
            del state["tracked"][mint]

    # 4) Filtre : explosion (volume 24 h) ou momentum précoce (volume de la dernière heure)
    recent_words = set()
    for _, n in state["names"]:
        recent_words |= words(n)
    candidates = []
    for mint, (created, name, symbol) in state["tracked"].items():
        s = stats.get(mint)
        if not s or mint in state["alerted"]:
            continue
        age_h = (now - created) / 3600
        signal = classify(s, age_h)
        if not signal:
            continue
        s = {**s, "name": s["name"] or name, "symbol": s["symbol"] or symbol}
        if words(s["name"]) & recent_words:
            print(f"♻️ {s['name']} : sujet déjà signalé récemment, ignoré.")
            continue
        rank = (1 if signal.startswith("🔥") else 0, s["vol1"])
        candidates.append((rank, mint, age_h, s, signal))
    candidates.sort(key=lambda c: c[0], reverse=True)
    print(f"🔎 {len(candidates)} token(s) tendance trouvé(s).")

    # 5) Alertes
    sent = 0
    for rank, mint, age_h, st, signal in candidates:
        if sent >= MAX_ALERTS:
            break
        if words(st["name"]) & recent_words:
            continue   # un autre token du même sujet vient d'être envoyé dans ce passage
        print(f"{signal[:2]} {st['name']} (${st['symbol']}) vol24 ${st['vol']:,.0f} vol1h ${st['vol1']:,.0f}")
        ai = ask_ai(st["name"], st["symbol"], get_description(mint))
        if ai is None:
            continue   # on réessaiera au prochain passage
        send_text(build_message(mint, st, age_h, ai, count_similar(st["name"], st["symbol"], mint), signal))
        state["alerted"][mint] = now
        state["names"].append([now, st["name"]])
        recent_words |= words(st["name"])
        sent += 1

    save_state(state)
    return sent


def main():
    if not all([TELEGRAM_TOKEN, CHAT_ID, GROQ_API_KEY]):
        print("❌ Il manque TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID ou GROQ_API_KEY.")
        return
    state = load_state()
    start = time.time()
    total, first = 0, True
    # Un passage dure ~9 minutes : écoute de 90 s, analyse, et on recommence.
    while time.time() - start < RUN_SECONDS:
        total += cycle(state, LISTEN_SECONDS, first) or 0
        first = False
    print(f"Fin : {total} alerte(s) envoyée(s).")


if __name__ == "__main__":
    main()

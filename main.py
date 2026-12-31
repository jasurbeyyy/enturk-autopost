"""Ishga tushirish nuqtasi.

  python main.py                 — botni ishga tushirish (doimiy ishlaydi)
  python main.py --check         — kalitlar, bot, kanal va ovozlarni tekshirish
  python main.py --dry-run TUR   — bitta postni tayyorlab out/ papkasiga saqlash (Telegram'ga yubormaydi)
"""
from __future__ import annotations

import argparse
from pathlib import Path
import asyncio
import logging
import os
import sys
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler

import httpx

from enturk.settings import ROOT, Settings, load_settings


def setup_logging(s: Settings) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    fh = RotatingFileHandler(s.data_dir / "bot.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.handlers = [sh, fh]
    if os.getenv("GITHUB_ACTIONS") == "true":
        class GHHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                level = "error" if record.levelno >= logging.ERROR else "warning"
                gh_annotate(level, f"{record.name}: {record.getMessage()}"[:900])
        gh = GHHandler(level=logging.WARNING)
        root.addHandler(gh)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def apply_mock(s: Settings) -> None:
    voices = s.cfg["elevenlabs"]["voices"]
    for k, v in list(voices.items()):
        if not v or v.startswith("PUT_"):
            voices[k] = f"mock-{k.split('_')[1]}"


def clients(s: Settings):
    if s.mock:
        from enturk.mock import FakeEleven, FakeGemini
        return FakeGemini(), FakeEleven()
    from enturk.eleven import ElevenClient
    from enturk.gemini import GeminiClient
    return (GeminiClient(s.gemini_key, s.cfg["models"]["text"], s.cfg["models"]["image"],
                         text_fallbacks=s.cfg["models"].get("text_fallbacks")),
            ElevenClient(s.eleven_key, s.cfg["elevenlabs"]["model_id"]))


async def dry_run(s: Settings, type_key: str) -> None:
    from enturk.db import DB
    from enturk.pipeline import Pipeline
    gemini, eleven = clients(s)
    db = DB(s.data_dir / "dryrun.db")
    if type_key in ("kunlik_test", "test"):
        from enturk.quiz import make_quiz_set, poll_explanation, poll_options, preview_chunks
        try:
            qs = await make_quiz_set(s, db, gemini, now=datetime.now(timezone.utc))
        finally:
            await gemini.aclose()
            await eleven.aclose()
        out = ROOT / "out"
        out.mkdir(exist_ok=True)
        stem = f"test_{datetime.now():%Y%m%d_%H%M%S}"
        (out / f"{stem}.jpg").write_bytes(qs.image)
        print(qs.intro_caption + "\n\n" + "\n\n".join(preview_chunks(qs)))
        print(f"\n✅ Tayyor: out/{stem}.jpg")
        gh_annotate("notice", f"Testlar tayyor: {qs.level}, rad etilgan: {qs.qa.get('rejected')}\n"
                    + "\n".join(qs.qa.get("reasons", []))[:3500])
        gh_annotate("notice", "\n".join(
            f"{i}. {q['question']}\n   " + " / ".join(poll_options(q)) + f"\n   {poll_explanation(q)}"
            for i, q in enumerate(qs.questions, 1))[:3900])
        return
    try:
        r = await Pipeline(s, db, gemini, eleven).run(type_key, now=datetime.now(timezone.utc))
    finally:
        await gemini.aclose()
        await eleven.aclose()
    out = ROOT / "out"
    out.mkdir(exist_ok=True)
    stem = f"{type_key}_{datetime.now():%Y%m%d_%H%M%S}"
    (out / f"{stem}.jpg").write_bytes(r.image)
    (out / f"{stem}.mp3").write_bytes(r.audio)
    (out / f"{stem}.html.txt").write_text(r.caption_html, encoding="utf-8")
    print(f"\n✅ Tayyor: out/{stem}.jpg / .mp3 / .html.txt")
    print(f"Daraja: {r.level} | Uslub: {r.style_id} | QA: {r.qa}\n")
    print(r.caption_html)


def gh_annotate(level: str, msg: str) -> None:
    """GitHub Actions'da natijani izoh (annotation) sifatida ko'rsatish."""
    if os.getenv("GITHUB_ACTIONS") == "true":
        clean = msg.replace("%", "%25").replace("\r", "").replace("\n", "%0A")
        print(f"::{level} title=EnTurk::{clean}", flush=True)


async def check(s: Settings) -> None:
    ok = True
    lines: list[str] = []

    def res(good: bool, msg: str) -> None:
        nonlocal ok
        ok &= good
        line = ("✅ " if good else "❌ ") + msg
        print(line)
        lines.append(line)
        gh_annotate("notice" if good else "error", line)

    async with httpx.AsyncClient(timeout=30) as http:
        # Telegram
        if not s.bot_token:
            res(False, "TELEGRAM_BOT_TOKEN yo'q")
        else:
            r = (await http.get(f"https://api.telegram.org/bot{s.bot_token}/getMe")).json()
            res(r.get("ok", False), f"Bot: @{r.get('result', {}).get('username')}" if r.get("ok") else f"Bot: {r}")
            if r.get("ok"):
                bot_id = r["result"]["id"]
                m = (await http.get(f"https://api.telegram.org/bot{s.bot_token}/getChatMember",
                                    params={"chat_id": s.channel, "user_id": bot_id})).json()
                st = m.get("result", {})
                good = st.get("status") == "administrator" and st.get("can_post_messages", False)
                res(good, f"Kanal {s.channel}: bot admin va post yoza oladi" if good
                    else f"Kanal {s.channel}: bot admin emas yoki post yozish huquqi yo'q ({m})")
        res(bool(s.admin_ids), f"ADMIN_IDS: {s.admin_ids}" if s.admin_ids else "ADMIN_IDS bo'sh (botga /start yozib ID'ni oling)")

        # Gemini
        if s.gemini_key:
            from enturk.gemini import GeminiClient, GeminiError
            g = GeminiClient(s.gemini_key, s.cfg["models"]["text"], s.cfg["models"]["image"],
                         text_fallbacks=s.cfg["models"].get("text_fallbacks"))
            try:
                try:
                    txt, _ = await g.generate_text("Answer briefly.", "Say 'merhaba' in one word.",
                                                   json_mode=False)
                    res(True, f"Gemini matn modeli: {txt.strip()[:30]}")
                except GeminiError as exc:
                    res(False, f"Gemini matn: {str(exc)[:200]}")
                if s.cfg["models"].get("image_mode", "grafika") != "gemini":
                    res(True, "Rasm: Gemini'siz grafika rejimi (kod chizadi)")
                else:
                    try:
                        img = await g.generate_image("A small red tulip on a white background, no text.")
                        res(True, f"Gemini rasm modeli: {len(img) // 1024} KB rasm yaratildi")
                    except GeminiError as exc:
                        res(False, f"Gemini rasm modeli: {str(exc)[:200]}")
            finally:
                await g.aclose()
        else:
            res(False, "GEMINI_API_KEY yo'q")

        # Unsplash
        if s.unsplash_key:
            from enturk.photo import UnsplashClient, UnsplashError
            u = UnsplashClient(s.unsplash_key)
            try:
                found = await u.search("istanbul", per_page=1)
                res(bool(found), f"Unsplash: ulandi, shu soatda qolgan so'rovlar: {u.remaining}")
            except (UnsplashError, httpx.HTTPError) as exc:
                res(False, f"Unsplash: {str(exc)[:200]}")
            finally:
                await u.aclose()
        else:
            msg = "⚪ UNSPLASH_ACCESS_KEY yo'q — postlarga faqat illyustratsiya chiziladi"
            print(msg)
            lines.append(msg)
            gh_annotate("notice", msg)

        # ElevenLabs
        if s.eleven_key:
            from enturk.eleven import ElevenClient, ElevenError
            e = ElevenClient(s.eleven_key, s.cfg["elevenlabs"]["model_id"])
            try:
                sub = await e.subscription()
                left = sub.get("character_limit", 0) - sub.get("character_count", 0)
                res(True, f"ElevenLabs: tarif {sub.get('tier')}, qolgan belgilar: {left}")
                for k, vid in s.cfg["elevenlabs"]["voices"].items():
                    if not vid or vid.startswith("PUT_"):
                        res(False, f"Ovoz {k}: config.yaml'da ID kiritilmagan")
                        continue
                    try:
                        v = await e.get_voice(vid)
                        res(True, f"Ovoz {k}: {v.get('name')}")
                    except ElevenError as exc:
                        res(False, f"Ovoz {k}: {exc}")
            except Exception as exc:  # noqa: BLE001
                res(False, f"ElevenLabs: {exc}")
            finally:
                await e.aclose()
        else:
            msg = "⚪ ElevenLabs kaliti yo'q — postlar audiosiz chiqadi (keyin qo'shish mumkin)"
            print(msg)
            lines.append(msg)
            gh_annotate("notice", msg)
    final = "Hammasi tayyor! 🎉" if ok else "Yuqoridagi ❌ bandlarni tuzating."
    print("\n" + final)
    gh_annotate("notice" if ok else "error", final)
    # natijani adminga Telegram'da ham yuborish
    if s.bot_token and s.admin_ids:
        import html as _html
        from enturk.telegram_api import TelegramAPI, TelegramError
        tg = TelegramAPI(s.bot_token)
        try:
            await tg.send_message(s.admin_ids[0], "🔎 <b>Tekshiruv natijasi</b>\n\n"
                                  + _html.escape("\n".join(lines)) + "\n\n" + final)
        except TelegramError as exc:
            gh_annotate("error", f"Adminga xabar yuborilmadi: {exc} (botga /start yozganmisiz?)")
        finally:
            await tg.aclose()
    if not ok:
        raise SystemExit(1)


async def run_slot(s: Settings, test_type: str | None, quiz_test: bool = False) -> None:
    """GitHub Actions rejimi: navbatdagi post yoki kunlik testlar (yoki sinov) uchun to'liq sikl."""
    from enturk.db import DB
    from enturk.oneshot import SlotRunner, utcnow
    from enturk.pipeline import Pipeline
    from enturk.quiz_runner import QuizRunner
    from enturk.telegram_api import TelegramAPI
    if not s.bot_token or not s.admin_ids:
        raise SystemExit("TELEGRAM_BOT_TOKEN va ADMIN_IDS kerak (GitHub Secrets)")
    if test_type and test_type not in s.cfg["post_types"]:
        raise SystemExit(f"Noma'lum tur: {test_type}. Turlar: {', '.join(s.cfg['post_types'])}")
    gemini, eleven = clients(s)
    tg = TelegramAPI(s.bot_token)
    db = DB(s.data_dir / "enturk.db")
    try:
        posts = SlotRunner(s, db, Pipeline(s, db, gemini, eleven), tg)
        quizzes = QuizRunner(s, db, gemini, tg)
        if quiz_test:
            await quizzes.run(test=True)
        elif test_type:
            await posts.run(test_type=test_type)
        else:
            # qaysi vaqti oldinroq bo'lsa, o'shani qilamiz (kechikkan test yoki post)
            now = utcnow()
            post_slot = posts.find_slot(now)
            quiz_slot = quizzes.find_slot(now)
            if post_slot and (not quiz_slot or post_slot[0] <= quiz_slot):
                await posts.run()
            else:
                await quizzes.run()
    finally:
        await gemini.aclose()
        await eleven.aclose()
        await tg.aclose()


async def run_republish(s: Settings, draft_id: int | None) -> None:
    from enturk.db import DB
    from enturk.republish import republish
    from enturk.telegram_api import TelegramAPI
    if not s.bot_token:
        raise SystemExit("TELEGRAM_BOT_TOKEN kerak (GitHub Secrets)")
    tg = TelegramAPI(s.bot_token)
    try:
        await republish(s, DB(s.data_dir / "enturk.db"), tg, draft_id)
    finally:
        await tg.aclose()


async def run_announce(s: Settings, folder: str) -> None:
    """elon/<papka>/ dagi e'lonni kanalga chiqaradi (bazaga yozmaydi).

    Papkada PDF bo'lsa — PDF fayl sifatida (caption.html tag yozuv, thumb.jpg muqova rasmchasi);
    slayd_1.jpg, slayd_2.jpg… bo'lsa — bitta karusel (albom); aks holda post.jpg rasm sifatida, caption.html bilan.
    """
    from enturk.telegram_api import TelegramAPI
    d = Path(folder) if Path(folder).is_absolute() else Path(__file__).resolve().parent / "elon" / folder
    caption = (d / "caption.html").read_text(encoding="utf-8").strip()
    pdfs = sorted(d.glob("*.pdf"))
    slides = sorted(d.glob("slayd_*.jpg"))
    if not s.bot_token:
        raise SystemExit("TELEGRAM_BOT_TOKEN kerak (GitHub Secrets)")
    tg = TelegramAPI(s.bot_token)
    try:
        if pdfs:
            thumb = d / "thumb.jpg"
            m = await tg.send_document(s.channel, pdfs[0].read_bytes(), pdfs[0].name, caption,
                                       thumb.read_bytes() if thumb.exists() else None)
        elif slides:
            m = (await tg.send_album(s.channel, [f.read_bytes() for f in slides], caption))[0]
        else:
            m = await tg.send_photo(s.channel, (d / "post.jpg").read_bytes(), caption)
        print(f"Kanalga chiqdi: {d.name} → {s.channel} (xabar {m['message_id']})")
        for admin in s.admin_ids:
            await tg.send_message(admin, f"✅ <b>E'lon kanalga chiqdi</b> ({d.name})")
    finally:
        await tg.aclose()


async def list_voices(s: Settings) -> None:
    from enturk.eleven import ElevenClient
    e = ElevenClient(s.eleven_key, s.cfg["elevenlabs"]["model_id"])
    try:
        voices = await e.list_voices()
    finally:
        await e.aclose()
    print(f"{'NOMI':28} {'VOICE_ID':24} TAVSIF")
    for v in voices:
        lab = v.get("labels") or {}
        desc = ", ".join(str(x) for x in (lab.get("gender"), lab.get("accent"), lab.get("language"),
                                          lab.get("age")) if x)
        print(f"{v.get('name', '')[:27]:28} {v.get('voice_id', ''):24} {desc}")


async def design_samples(s: Settings, n: int) -> None:
    """Kreativ dizayn namunalari: oxirgi postlar mavzularida N ta rasm chizib out/dizayn/ ga saqlaydi.
    Telegram'ga hech narsa yubormaydi, bazani o'zgartirmaydi."""
    import json as _json
    from enturk import design, graphics, photo
    from enturk.agents import qa
    from enturk.db import DB
    gemini, eleven = clients(s)
    db = DB(s.data_dir / "enturk.db")
    rows = [r for r in db.recent(days=40) if r["post_type"] in s.cfg["post_types"] and r.get("topic")]
    out = ROOT / "out" / "dizayn"
    out.mkdir(parents=True, exist_ok=True)
    recent: list[dict] = []
    done = 0
    try:
        for i, r in enumerate(rows[: n * 2]):
            if done >= n:
                break
            pt = s.post_type(r["post_type"])
            title = graphics.clean_title(r.get("title") or r["topic"]) or r["topic"]
            kicker = f"{pt['title']} · {r.get('level') or ''}".strip(" ·")
            if s.photo_allowed(r["post_type"]):
                u = photo.UnsplashClient(s.unsplash_key)
                try:
                    jpg, meta = await photo.make(
                        gemini, u, title=title, rubric=pt["title"], level=r.get("level") or "",
                        summary="; ".join(r["items"][:10]), brief=r["topic"],
                        words=design.image_words(r["items"], r["post_type"]), kicker=kicker,
                        logo_path=ROOT / "assets" / "logo_white.png", recent=recent)
                    recent.insert(0, meta)
                    done += 1
                    (out / f"{done:02d}_foto_{r['post_type']}.jpg").write_bytes(jpg)
                    print(f"{done:02d} {r['post_type']:18} FOTO {meta['photo_layout']:9} {meta['placement']:12} "
                          f"{meta['font']:20} {meta['concept']} | {meta['credit']['name']}")
                    continue
                except Exception as exc:  # noqa: BLE001
                    gh_annotate("warning", f"{title}: foto ishlamadi ({str(exc)[:150]}) — illyustratsiya")
                finally:
                    await u.aclose()
            try:
                jpg, meta = await design.design(
                    gemini, title=title, rubric=pt["title"], level=r.get("level") or "",
                    summary="; ".join(r["items"][:10]), brief=r["topic"],
                    words=design.image_words(r["items"], r["post_type"]),
                    kicker=f"{pt['title']} · {r.get('level') or ''}".strip(" ·"),
                    logo_path=ROOT / "assets" / "logo_white.png", recent=recent,
                    check=lambda img, **kw: qa.check_image(gemini, img, **kw))
            except Exception as exc:  # noqa: BLE001
                gh_annotate("warning", f"{title}: {exc}")
                continue
            recent.insert(0, meta)
            done += 1
            (out / f"{done:02d}_{r['post_type']}.jpg").write_bytes(jpg)
            print(f"{done:02d} {r['post_type']:18} {meta['font']:20} {meta['placement']:12} "
                  f"{meta['direction'][:50]} | {meta['concept'][:90]}")
        (out / "meta.json").write_text(_json.dumps(recent, ensure_ascii=False, indent=1))
    finally:
        await gemini.aclose()
        await eleven.aclose()
    gh_annotate("notice", f"Dizayn namunalari: {done} ta")


def main() -> None:
    p = argparse.ArgumentParser(description="Jasur | Turk tili avtopost")
    p.add_argument("--check", action="store_true", help="kalitlar va ulanishlarni tekshirish")
    p.add_argument("--dry-run", metavar="TUR", help="postni out/ ga saqlash, Telegram'siz")
    p.add_argument("--slot", action="store_true", help="GitHub rejimi: navbatdagi post")
    p.add_argument("--test", metavar="TUR", help="GitHub rejimi: sinov posti")
    p.add_argument("--test-quiz", action="store_true", help="GitHub rejimi: sinov testlari (adminga)")
    p.add_argument("--republish", nargs="?", const="0", metavar="ID",
                   help="chiqmay qolgan postni qayta chiqarish (ID bo'lmasa — bugungi oxirgisi)")
    p.add_argument("--announce", metavar="PAPKA", help="elon/PAPKA dagi e'lonni kanalga chiqarish")
    p.add_argument("--voices", action="store_true", help="ElevenLabs ovozlari ro'yxati")
    p.add_argument("--design-samples", type=int, metavar="N", help="N ta kreativ dizayn namunasi (out/dizayn)")
    a = p.parse_args()
    s = load_settings()
    setup_logging(s)
    if s.mock:
        apply_mock(s)
    if a.check:
        asyncio.run(check(s))
    elif a.dry_run:
        asyncio.run(dry_run(s, a.dry_run))
    elif a.slot or a.test or a.test_quiz:
        asyncio.run(run_slot(s, a.test, quiz_test=a.test_quiz))
    elif a.republish is not None:
        asyncio.run(run_republish(s, int(a.republish or 0) or None))
    elif a.announce:
        asyncio.run(run_announce(s, a.announce))
    elif a.voices:
        asyncio.run(list_voices(s))
    elif a.design_samples:
        asyncio.run(design_samples(s, a.design_samples))
    else:
        from enturk.bot import run
        run(s)


if __name__ == "__main__":
    main()

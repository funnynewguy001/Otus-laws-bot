"""
Бот базы законов: качает с форума Majestic правила и законы всех штатов и выкладывает
их на GitHub, чтобы программа брала готовую базу выбранного штата без браузера и входа.

Запускается из GitHub Actions (.github/workflows/laws-bot.yml) на раннере владельца.
Вход на форум — служебный аккаунт бота: переменные OTUS_FORUM_LOGIN / OTUS_FORUM_PASSWORD
(секреты репозитория). Выкладка — gh с токеном GH_TOKEN (секрет RELEASE_TOKEN).

Результат в релизе `laws` (пре-релиз — не мешает автообновлению программы):
  laws-<штат>.zip  — laws/<штат>/*.txt + data/codex/<штат>.json (памятки)
  rules.zip        — rules/*.txt (общие правила Majestic)
  index.json       — {"date", "states": {штат: {file, sha256, size, date}}, "rules": {...}}

Защита:
  • штат не скачался → в index остаётся прошлая запись, старый архив на GitHub не трогаем;
  • форум придерживает (код 7 или «придержал» на уставах) → запуск заканчивается, база уходит в конец
    очереди (index["tried"]), и HOLD_H часов бот на форум не ходит вовсе (laws_out/forum_hold.json):
    с 27.11.2026 после придержки форум закрывает адрес сервера ровно на 12 часов, и каждый час бот
    впустую ждал по 2,5 минуты на двух штатах;
  • форум не отвечает с первой страницы (адрес закрыт) → стоп до следующего запуска, второй штат не трогаем,
    штат в конец очереди не уходит (он ни при чём);
  • запуски каждый час по 1–2 базы с медленным темпом (OTUS_BOT_GAP) — «не долбить» (владелец);
  • главные базы (PRIORITY: Орландо, правила) — первыми, если их не проверяли 6+ часов;
  • между штатами пауза — не долбим форум.

Локально:  python tools/laws_bot.py --only orlando --no-upload
"""
import argparse
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import servers  # noqa: E402

REPO = os.environ.get("OTUS_LAWS_REPO", "rickdiculous-dev/Otus-SKDA")
TAG = "laws"
OUT = os.path.join(ROOT, "laws_out")
GAP_SEC = 300         # 5 мин между штатами: неизменённые темы не качаются, запросов мало
THROTTLED = 7         # код update_laws: форум придерживает запросы
# После придержки форума — столько часов не ходим на форум (с 27.11.2026 адрес закрывается ровно на 12 ч:
# придержка 03:09 → снова пускает 15:08, 15:14 → 03:11, 03:20 → ~15:15, 16:08 → 04:10, 04:18 → ~16:20).
HOLD_FILE = os.path.join(OUT, "forum_hold.json")
try:
    HOLD_H = max(0.0, float(os.environ.get("OTUS_BOT_HOLD_H") or 12))
except ValueError:
    HOLD_H = 12.0
# Главные базы — в начале запуска, пока форум «свежий» (владелец 24.11.2026: «главный штат
# для скачивания — Орландо»). Раньше первыми шли 6 ни разу не скачанных штатов: каждую ночь они
# падали первыми, Орландо не обновлялся с 20.11, правила проекта — с 19.11. Переопределяется
# переменной OTUS_LAWS_PRIORITY («orlando,rules»). Запуски теперь каждый час по 1–2 базы
# («делать прям медленно, 16 часов»), поэтому главные идут первыми, только если их не проверяли
# дольше PRIORITY_EVERY_H часов — иначе они забирали бы все места и до остальных штатов не доходило.
PRIORITY = [x.strip() for x in os.environ.get("OTUS_LAWS_PRIORITY", "orlando,rules").split(",") if x.strip()]
try:
    PRIORITY_EVERY_H = float(os.environ.get("OTUS_LAWS_PRIORITY_EVERY_H") or 6)
except ValueError:
    PRIORITY_EVERY_H = 6.0


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _zip(name: str, entries: list[str]) -> str | None:
    """entries — пути относительно ROOT (файлы и папки). Без единого .txt → None."""
    files = []
    for e in entries:
        p = os.path.join(ROOT, e)
        if os.path.isfile(p):
            files.append(e)
        elif os.path.isdir(p):
            for dp, _, fn in os.walk(p):
                for f in fn:
                    # _cloud.json — отметка у человека «какая версия с GitHub стоит», в архив не кладём
                    if f.endswith((".txt", ".json")) and f != "_cloud.json":
                        files.append(os.path.relpath(os.path.join(dp, f), ROOT))
    if not any(f.endswith(".txt") for f in files):
        return None
    os.makedirs(OUT, exist_ok=True)
    out = os.path.join(OUT, name)
    tmp = out + ".tmp"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(files):
            z.write(os.path.join(ROOT, f), f.replace("\\", "/"))
    os.replace(tmp, out)
    return out


def old_index() -> dict:
    url = f"https://github.com/{REPO}/releases/download/{TAG}/index.json"
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            d = json.loads(r.read().decode("utf-8"))
        if isinstance(d, dict) and isinstance(d.get("states"), dict):
            return d
    except Exception as e:
        print(f"прошлого index.json нет ({type(e).__name__}) — начинаю с чистого")
    return {"states": {}, "rules": None}


def gh_exe() -> str:
    return shutil.which("gh") or r"C:\Program Files\GitHub CLI\gh.exe"


def gh(*args) -> subprocess.CompletedProcess:
    return subprocess.run([gh_exe(), *args], capture_output=True, text=True, encoding="utf-8", errors="replace")


def ensure_release() -> None:
    if gh("release", "view", TAG, "-R", REPO).returncode == 0:
        return
    r = gh("release", "create", TAG, "-R", REPO, "--prerelease", "--latest=false",
           "--title", "Базы законов (бот)",
           "--notes", "Готовые базы законов и правил по штатам. Обновляет бот; программа качает сама.")
    if r.returncode != 0:
        raise SystemExit(f"не создать релиз {TAG}: {r.stderr.strip()[-300:]}")


def fetch(args: list[str]) -> tuple[int, bool, bool]:
    """Тот же загрузчик, что в программе, отдельным процессом (свой браузер на каждый штат).
    Сначала кладём прошлую базу штата с GitHub: рабочая папка раннера каждый раз чистая, и без
    этого неполная загрузка (форум придержал) выкладывала урезанную базу — у Orlando 38 из ~80.
    update_laws при неполной загрузке недокачанное не удаляет (keep_missing)."""
    sid = "rules" if args == ["--rules"] else (args[1] if len(args) == 2 else "")
    if sid:
        try:
            import laws_cloud
            laws_cloud.APP_DIR = ROOT
            if laws_cloud.fetch(sid, log=lambda m: print("  " + m)):
                print(f"  {sid}: прошлая база с GitHub на месте — дополняю с форума")
        except Exception as e:
            print(f"  прошлую базу взять не вышло ({type(e).__name__}) — качаю с нуля")
    held = down = answered = False
    pr = subprocess.Popen([sys.executable, "-u", os.path.join(ROOT, "update_laws.py"), *args], cwd=ROOT,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          encoding="utf-8", errors="replace")
    for line in pr.stdout:
        print(line, end="", flush=True)
        if "Найдено тем" in line or "вход выполнен" in line:
            answered = True           # форум отдал страницы — дальнейшие сбои уже не «закрыт с порога»
        if "придержал" in line:
            held = True
        if "ERR_CONNECTION" in line or "ERR_TIMED_OUT" in line or "ERR_NAME_NOT_RESOLVED" in line:
            down = True               # форум не открывается вовсе (блок по адресу / лежит)
        # 27–29.11.2026: при закрытом адресе Chromium не успевает сказать ERR_CONNECTION_* — первая же
        # страница падает «Page.goto: Timeout 45000ms exceeded». Раньше это считалось сбоем штата:
        # бот ставил штат в конец очереди и через 5 минут так же ждал на втором.
        if not answered and "Timeout" in line and "exceeded" in line:
            down = True
    return pr.wait(), held, down


def hold_left() -> tuple[float, str]:
    """(сколько часов ещё не ходить на форум, с какого времени) после придержки; файла нет/кривой — (0, "").
    Время из будущего (часы сбились, файл подменён) — не ждём: иначе бот замолчал бы надолго."""
    try:
        with open(HOLD_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        since = d.get("since") if isinstance(d, dict) else None
    except (OSError, ValueError):
        return 0.0, ""
    if not isinstance(since, str):
        return 0.0, ""
    h = hours_since(since)
    if h < 0 or h == float("inf"):
        return 0.0, ""
    return max(0.0, HOLD_H - h), since


def set_hold(job: str) -> None:
    """Форум придержал — запомнить время: следующие HOLD_H часов запуски на форум не ходят."""
    try:
        os.makedirs(OUT, exist_ok=True)
        tmp = HOLD_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"since": now(), "job": job}, f, ensure_ascii=False)
        os.replace(tmp, HOLD_FILE)
    except OSError as e:
        print(f"  время придержки не записано ({type(e).__name__}) — следующий запуск попробует форум")


def last_touch(job: str, index: dict) -> str:
    """Когда базу в последний раз трогали: позже из двух дат — успешного обновления и НЕУДАЧНОЙ
    попытки (index["tried"]). Без второй даты штат, который форум не отдаёт, стоял бы первым в
    каждом запуске и занимал все места (при 1–2 базах за запуск до остальных бы не доходило).
    Строка ISO; кривая/пустая — «очень давно»."""
    rec = index.get("rules") if job == "rules" else (index.get("states") or {}).get(job)
    d = rec.get("date") if isinstance(rec, dict) else ""
    tried = index.get("tried") if isinstance(index.get("tried"), dict) else {}
    t = tried.get(job)
    return max(d if isinstance(d, str) else "", t if isinstance(t, str) else "")


def hours_since(iso: str) -> float:
    try:
        then = datetime.datetime.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return float("inf")
    return (datetime.datetime.now(datetime.timezone.utc) - then).total_seconds() / 3600


def pick_oldest(jobs: list, index: dict, n: int) -> list:
    """n баз, которые дольше всех не трогали (см. last_touch); которых нет и не пробовали — первыми."""
    return sorted(jobs, key=lambda j: (last_touch(j, index), jobs.index(j)))[:max(1, n)]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="один штат (id из servers.py) или rules")
    ap.add_argument("--no-upload", action="store_true", help="не выкладывать на GitHub")
    ap.add_argument("--batch", type=int, default=0,
                    help="сколько баз за запуск (самые старые первыми); 0 — все")
    a = ap.parse_args()

    ids = [s[0] for s in servers.SERVERS]
    jobs = ["rules"] + ids
    left, since = hold_left()
    if left > 0 and not a.only:
        # Ручной запуск (--only) пускаем: его запускают нарочно. По расписанию — ни одного запроса к форуму.
        print(f"Форум придержал бота в {since} и закрыл адрес — жду ещё ~{left:.1f} ч, этот запуск пропускаю.",
              flush=True)
        return 0
    index = old_index()
    if a.only:
        if a.only not in jobs:
            print(f"нет такого штата: {a.only}")
            return 2
        jobs = [a.only]
    else:
        # Сначала главные (PRIORITY, по порядку), потом самые устаревшие (которых нет — в самом
        # начале): если форум придержит и за ночь всё не успеется, следующей ночью бот начнёт
        # с недокачанного, но Орландо и правила — всё равно первыми.
        n = a.batch or len(jobs)
        first = [j for j in PRIORITY if j in jobs and hours_since(last_touch(j, index)) >= PRIORITY_EVERY_H]
        rest = pick_oldest([j for j in jobs if j not in first], index, len(jobs))
        jobs = (first + rest)[:max(1, n)]
        print("в этот запуск: " + ", ".join(jobs), flush=True)
    produced = []
    released = [False]

    def publish(z) -> bool:
        """Выложить архив штата (или только index.json, z=None) СРАЗУ после штата: раньше всё
        выкладывалось в самом конце, и остановка бота (или сбой на 15-м штате) теряла всё скачанное."""
        index["date"] = now()
        os.makedirs(OUT, exist_ok=True)
        ip = os.path.join(OUT, "index.json")
        with open(ip, "w", encoding="utf-8") as f:
            json.dump(index, f, ensure_ascii=False, indent=1)
        if a.no_upload:
            return True
        if not released[0]:
            ensure_release()
            released[0] = True
        r = gh("release", "upload", TAG, *([z] if z else []), ip, "--clobber", "-R", REPO)
        if r.returncode != 0:
            print(f"выкладка не удалась: {r.stderr.strip()[-300:]}")
            return False
        print(f"  выложено на GitHub: {os.path.basename(z) if z else 'index.json'}", flush=True)
        return True

    def mark_tried(job):
        """Неудачная попытка: время — в index["tried"], база уходит в конец очереди (last_touch).
        Прошлый архив базы на GitHub не трогаем — у людей остаётся рабочая версия."""
        if not isinstance(index.get("tried"), dict):
            index["tried"] = {}
        index["tried"][job] = now()
        publish(None)

    stopped_gently = down_stop = False
    for i, job in enumerate(jobs):
        if i:
            time.sleep(GAP_SEC)
        print(f"===== {job} =====", flush=True)
        rc, held_last, down = fetch(["--rules"] if job == "rules" else ["--server", job])
        if down and rc != 0:
            # Форум не отвечает совсем (адрес закрыт после придержки или форум лежит). Штат ни при чём —
            # в конец очереди его не ставим и index.json зря не перевыкладываем. Стучаться в следующий
            # штат — только продлевать блок: стоп до следующего запуска.
            print("Форум не открывается (адрес закрыт или форум лежит) — останавливаюсь, "
                  "попробую в следующий запуск.", flush=True)
            stopped_gently = down_stop = True
            break
        if rc == THROTTLED or (held_last and rc != 0):
            # Форум придержал. Запуски каждый час по 1–2 базы («не долбить, делать прям медленно» —
            # владелец 24.11.2026), поэтому не пережидаем внутри запуска, а сразу заканчиваем.
            # База — в конец очереди; адрес теперь закрыт на ~12 часов — до тех пор не ходим (HOLD_H).
            print(f"{job}: форум придержал — заканчиваю, следующая попытка через {HOLD_H:g} ч", flush=True)
            mark_tried(job)
            set_hold(job)
            stopped_gently = True
            break
        if rc != 0:
            print(f"{job}: не скачалось (код {rc}) — на GitHub остаётся прошлая версия", flush=True)
            mark_tried(job)
            continue
        if isinstance(index.get("tried"), dict):
            index["tried"].pop(job, None)          # скачалась — отметка о неудаче больше не нужна
        if job == "rules":
            z = _zip("rules.zip", ["rules"])
        else:
            z = _zip(f"laws-{job}.zip", [f"laws/{job}", f"data/codex/{job}.json"])
        if not z:
            print(f"{job}: пусто — не выкладываю")
        else:
            rec = {"file": os.path.basename(z), "sha256": sha256(z), "size": os.path.getsize(z), "date": now()}
            if job == "rules":
                index["rules"] = rec
            else:
                index["states"][job] = rec
            print(f"{job}: {rec['size'] // 1024} КБ готово", flush=True)
            if publish(z):
                produced.append(z)
        if held_last:
            # Законы штата выложены, но на уставах форум придержал: адрес сейчас закроют на ~12 часов.
            # Раньше бот ждал 30 минут и шёл на следующий штат — и каждый раз упирался в закрытый адрес.
            print(f"{job}: форум придержал на уставах — следующий штат через {HOLD_H:g} ч", flush=True)
            set_hold(job)
            stopped_gently = True
            break

    if not produced:
        # Остановились сами (форум придержал / адрес закрыт) — это не сбой: следующий запуск продолжит.
        # Красным помечаем только запуск, где ничего не вышло без такой причины.
        why = (" Форум не отвечает серверу — следующий запуск попробует снова." if down_stop else
               " Форум придержал — следующий запуск продолжит." if stopped_gently else "")
        print("Ничего не выложено." + why)
        return 0 if stopped_gently else 1
    print(f"Выложено за запуск: {len(produced)} архивов в {REPO} / {TAG}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

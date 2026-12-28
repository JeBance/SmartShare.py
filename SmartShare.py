#!/data/data/com.termux/files/usr/bin/python3
# -*- coding: utf-8 -*-
"""
SmartShare.py — файловый сервер для Termux: раздаёт содержимое папки по Wi-Fi.

Запуск:
    cd /data/data/com.termux/files/home/storage/shared/Моя_папка
    python share_server.py            # порт 8000, выбор папок интерактивно
    python share_server.py 8080       # порт 8080
    python share_server.py 8080 /sdcard/Download   # порт и папка
    python share_server.py --all      # раздать все папки без вопросов
    python share_server.py --select "1 3-5"

Открыть на любом устройстве в той же сети:  http://<IP-телефона>:8000

Зависимостей нет — только стандартная библиотека Python.
"""
import fcntl
import html
import io
import mimetypes
import os
import socket
import struct
import sys
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit, unquote_to_bytes

DEFAULT_PORT = 8000
TITLE = "SmartShare.py"
GITHUB_URL = "https://github.com/JeBance/SmartShare.py"
TERMUX_SHARED = "/data/data/com.termux/files/home/storage/shared"


def esc(s):
    return html.escape(str(s), quote=True)


def human_size(n):
    n = max(0, int(n))
    if n < 1024:
        return "%d Б" % n
    for unit in ("КБ", "МБ", "ГБ"):
        n /= 1024.0
        if n < 1024:
            return "%.1f %s" % (n, unit)
    return "%.1f ТБ" % (n / 1024.0)


def collect_ips():
    """Все IPv4/IPv6 адреса устройства, разделённые по семействам."""
    all_ips = set()
    v4 = set()
    v6 = set()

    net = "/sys/class/net"
    try:
        ifaces = [i for i in os.listdir(net) if i != "lo"]
    except OSError:
        ifaces = []
    for ifc in ifaces:
        try:
            oper = os.path.join(net, ifc, "operstate")
            if os.path.isfile(oper) and open(oper).read().strip() == "down":
                continue
        except Exception:
            pass
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            raw = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", ifc.encode("utf-8")))
            addr = socket.inet_ntoa(raw[20:24])
            s.close()
            if addr and addr != "0.0.0.0" and not addr.startswith("169.254."):
                all_ips.add(addr)
                v4.add(addr)
        except Exception:
            pass

    for fam, target in ((socket.AF_INET, "8.8.8.8"), (socket.AF_INET6, "2001:4860:4860::8888")):
        try:
            s = socket.socket(fam, socket.SOCK_DGRAM)
            s.connect((target, 80))
            a = s.getsockname()[0]
            s.close()
            if a and a not in ("0.0.0.0", "::", "::1", "127.0.0.1"):
                all_ips.add(a)
                if fam == socket.AF_INET:
                    v4.add(a)
                else:
                    v6.add(a)
        except Exception:
            pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            a = info[4][0]
            if a not in ("0.0.0.0", "::", "::1", "127.0.0.1"):
                all_ips.add(a)
                if ":" in a:
                    v6.add(a)
                else:
                    v4.add(a)
    except Exception:
        pass

    return {"all": sorted(all_ips), "v4": sorted(v4), "v6": sorted(v6)}


def parse_choice(text, names):
    """Разбирает «1 3 4-6», «2,5», «all»/пусто → индексы (0-based) в порядке ввода."""
    if not text:
        return []
    parts = text.replace(",", " ").split()
    out = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if p.lower() in ("all", "все", "всё"):
            return list(range(len(names)))
        if "-" in p:
            try:
                a, b = p.split("-", 1)
                lo, hi = int(a), int(b)
            except ValueError:
                continue
            if lo > hi:
                lo, hi = hi, lo
            for i in range(max(1, lo), min(len(names), hi) + 1):
                out.append(i - 1)
        else:
            try:
                n = int(p)
            except ValueError:
                continue
            if 1 <= n <= len(names):
                out.append(n - 1)
    seen = set()
    ordered = []
    for i in out:
        if i not in seen:
            seen.add(i)
            ordered.append(i)
    return ordered


def rus_obj(n):
    n = n % 100
    if 11 <= n <= 14:
        return "ов"
    n = n % 10
    if n == 1:
        return ""
    if 2 <= n <= 4:
        return "а"
    return "ов"


def in_allowed(target_real, root_real, allowed):
    """allowed=None → открыт весь корень. Иначе — только выбранные директории."""
    if allowed is None:
        return True
    if target_real == root_real:
        return True
    for d in allowed:
        if target_real == d or target_real.startswith(d + os.sep):
            return True
    return False


def collect_zip_entries(folder, allowed, limit):
    """Записи ZIP только из разрешённых путей; лимит записей."""
    entries = []
    folder_real = os.path.realpath(folder)
    for base, _dirs, fs in os.walk(folder):
        for f in fs:
            full = os.path.join(base, f)
            real = os.path.realpath(full)
            if not in_allowed(real, folder_real, allowed):
                continue
            entries.append((full, os.path.relpath(full, os.path.dirname(folder))))
            if len(entries) >= limit:
                return entries
    return entries


def search_entries(root, allowed, query, limit=400):
    """Рекурсивный поиск по разрешённым путям. Регистронезависимо, Unicode-safe."""
    q = query.casefold()
    if not q:
        return []
    root_real = os.path.realpath(root)
    hits = []
    for base, dirs, fs in os.walk(root):
        # обрезаем каталоги, не входящие в разрешённые
        dirs[:] = [d for d in dirs
                   if in_allowed(os.path.realpath(os.path.join(base, d)), root_real, allowed)]
        for name in list(dirs) + fs:
            full = os.path.join(base, name)
            real = os.path.realpath(full)
            if not in_allowed(real, root_real, allowed):
                continue
            if q in name.casefold():
                rel = os.path.relpath(full, root)
                hits.append((rel, os.path.isdir(full), name))
                if len(hits) >= limit:
                    return hits
    return hits


CSS = """
:root{
  --bg:#f4f1ea; --panel:#fdfbf6; --ink:#332b22; --muted:#7c7163;
  --line:#e4dccb; --gold:#b8860b; --gold-soft:#d4a017; --accent:#8a6d3b;
  --card:#ffffff; --shadow:0 1px 3px rgba(51,43,34,.08);
  --min-touch:44px;
}
@media (prefers-color-scheme:dark){
  :root{ --bg:#171410; --panel:#1f1b16; --ink:#efe6d8; --muted:#9a8f7e;
         --line:#332c23; --card:#241f19; --shadow:0 1px 3px rgba(0,0,0,.4); }
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--ink);
     font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif;
     -webkit-font-smoothing:antialiased}
.wrap{max-width:960px;margin:0 auto;padding:24px 20px 80px}
header{position:sticky;top:0;z-index:5;border-bottom:1px solid var(--line);
       backdrop-filter:blur(6px);padding:0 0 14px}
.brand{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.brand h1{font-size:clamp(1.15rem,3vw,1.5rem);letter-spacing:.5px;color:var(--gold);
          margin:0;font-family:Georgia,serif}
.sub{color:var(--muted);font-size:.92rem;margin-top:6px;word-break:break-all}
.mode{color:var(--muted);font-size:.82rem;margin:4px 0 0}
.toolbar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:16px 0 20px}
.toolbar input{flex:1 1 220px;min-width:180px;min-height:var(--min-touch);
               font:inherit;color:var(--ink);background:var(--card);border:1px solid var(--line);
               border-radius:10px;padding:10px 14px;font-size:.95rem}
.toolbar .btn{min-height:var(--min-touch);font:inherit;font-size:.9rem;color:var(--ink);
             background:var(--card);border:1px solid var(--line);border-radius:10px;
             padding:10px 16px;cursor:pointer;white-space:nowrap;text-decoration:none;
             display:inline-block}
.toolbar .btn:hover{border-color:var(--gold-soft);color:var(--gold)}
.count{color:var(--muted);font-size:.88rem;margin:0 0 10px}
.files{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:12px}
.fcard{background:var(--card);border:1px solid var(--line);border-radius:12px;
       padding:8px 10px;text-decoration:none;color:inherit;display:flex;gap:8px;
       align-items:center;transition:border-color .15s,transform .15s;min-height:var(--min-touch)}
.fcard:hover{border-color:var(--gold-soft);transform:translateY(-1px)}
.fcard .ico{flex:0 0 auto;font-size:.8rem}
.fcard .nm{flex:1 1 auto;min-width:0;font-weight:600;font-size:.8rem;word-break:break-word}
.fcard .meta{font-size:.6rem;color:var(--muted);white-space:nowrap}
.fcard.dir{border-left:4px solid var(--accent)}
.fcard.file{border-left:4px solid var(--line)}
.empty{text-align:center;color:var(--muted);padding:48px 0;font-size:.95rem}
.empty .big{font-size:2rem;display:block;margin-bottom:8px}
footer{max-width:960px;margin:0 auto;padding:22px 20px 60px;color:var(--muted);
       font-size:.8rem;border-top:1px solid var(--line);text-align:center}
footer a{color:var(--muted);display:inline-flex;align-items:center}
footer a:hover{color:var(--gold)}
.note{background:var(--card);border:1px dashed var(--gold-soft);border-radius:12px;
      padding:14px 16px;font-size:.9rem;margin:0 0 20px}
@media (min-width:640px){
  .files{grid-template-columns:repeat(auto-fill,minmax(260px,1fr))}
}
@media (min-width:1024px){ .wrap{padding:36px 28px 120px} }
"""

GITHUB_SVG = ('<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" '
              'viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">'
              '<path d="M12 .5C5.65.5.5 5.65.5 12c0 5.08 3.29 9.39 7.86 10.91.58.11.79-.25.79-.56 '
              '0-.28-.01-1.02-.02-2-3.2.7-3.88-1.54-3.88-1.54-.52-1.33-1.28-1.68-1.28-1.68-1.05-.72.08-.7.08-.7 '
              '1.16.08 1.77 1.19 1.77 1.19 1.03 1.77 2.7 1.26 3.36.96.1-.75.4-1.26.73-1.55-2.55-.29-5.23-1.28-5.23-5.7 '
              '0-1.26.45-2.29 1.19-3.1-.12-.29-.52-1.46.11-3.05 0 0 .97-.31 3.18 1.18a11.1 11.1 0 0 1 5.8 0c2.2-1.49 '
              '3.17-1.18 3.17-1.18.63 1.59.23 2.76.11 3.05.74.81 1.19 1.84 1.19 3.1 0 4.43-2.69 5.41-5.25 5.69.41.35.78 '
              '1.05.78 2.12 0 1.53-.01 2.76-.01 3.14 0 .31.21.68.8.56A11.51 11.51 0 0 0 23.5 12C23.5 5.65 18.35.5 12 .5z"/>'
              '</svg>')


def page(title, body):
    return ("<!DOCTYPE html>\n<html lang=\"ru\"><head><meta charset=\"utf-8\">\n"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            "<title>" + esc(title) + "</title>\n<style>" + CSS + "</style>\n"
            "</head><body>\n" + body + "\n<footer>"
            '<a href="' + GITHUB_URL + '" target="_blank" rel="noopener noreferrer" '
            'title="SmartShare.py на GitHub">' + GITHUB_SVG + '</a>'
            "</footer>\n</body></html>")


def search_results_body(query, hits):
    parts = ['<div class="wrap"><header><div class="brand">'
             '<h1>' + TITLE + '</h1></div>'
             '<div class="sub">Поиск: <b>' + esc(query) + '</b></div>'
             '</header>']
    parts.append('<div class="toolbar">'
                 '<a class="btn" href="./">← Назад</a>'
                 '</div>')
    if not hits:
        parts.append('<div class="empty"><span class="big">&#128269;</span>Ничего не найдено.</div>')
    else:
        parts.append('<div class="count">Найдено: %d объект%s</div>' % (len(hits), rus_obj(len(hits))))
        parts.append('<div class="files">')
        for rel, is_dir, name in hits:
            href = quote(rel.replace(os.sep, "/")) + ("/" if is_dir else "")
            if is_dir:
                parts.append('<a class="fcard dir" href="%s"><span class="ico">&#128193;</span>'
                             '<span class="nm">%s</span><span class="meta">%s</span></a>'
                             % (esc(href), esc(rel), esc("папка")))
            else:
                parts.append('<a class="fcard file" href="%s"><span class="ico">&#128196;</span>'
                             '<span class="nm">%s</span></a>'
                             % (esc(href), esc(rel)))
        parts.append('</div>')
    parts.append('</div>')
    return page("Поиск · " + TITLE, "\n".join(parts))


def listing_body(root, rel, ips, port, allowed, selected_names, query=""):
    parts = []
    parts.append('<div class="wrap"><header>'
                 '<div class="brand">'
                 '<h1>' + TITLE + '</h1></div>'
                 '<div class="sub">%s</div>'
                 '</header>' % esc(root))

    files = []
    dirs = []
    try:
        entries = sorted(os.listdir(root), key=lambda n: n.lower())
    except OSError:
        entries = []
    root_real = os.path.realpath(root)
    for name in entries:
        full = os.path.join(root, name)
        if not in_allowed(os.path.realpath(full), root_real, allowed):
            continue
        if os.path.isdir(full):
            dirs.append(name)
        elif os.path.isfile(full):
            files.append(name)

    has_parent = os.path.abspath(root) != os.path.abspath(rel)
    total = len(dirs) + len(files)

    parts.append('<form class="toolbar" method="get" action="">'
                 '<input id="q" name="q" type="search" placeholder="Поиск по доступным папкам…" '
                 'autocomplete="off" value="%s">'
                 '<button class="btn" type="submit">Найти</button>'
                 '<a class="btn" href="?zip=1">Скачать всё (ZIP)</a>'
                 '</form>' % esc(query))
    if total == 0 and not has_parent:
        parts.append('<div class="empty"><span class="big">&#128193;</span>Папка пуста.<br>Положите файлы и обновите страницу.</div>')
    else:
        parts.append('<div class="count">%s — %d объект%s</div>'
                     % (esc(os.path.basename(root) or root), total, rus_obj(total)))
        parts.append('<div class="files">')
        if has_parent:
            parts.append('<a class="fcard dir" href="../"><span class="ico">&#9664;</span>'
                         '<span class="nm">..</span><span class="meta">на уровень выше</span></a>')
        for d in dirs:
            href = esc(quote(d)) + "/"
            parts.append('<a class="fcard dir" href="%s"><span class="ico">&#128193;</span>'
                         '<span class="nm">%s</span><span class="meta">папка</span></a>'
                         % (href, esc(d)))
        for f in files:
            full = os.path.join(root, f)
            try:
                sz = human_size(os.path.getsize(full))
            except OSError:
                sz = "—"
            href = esc(quote(f))
            parts.append('<a class="fcard file" href="%s"><span class="ico">&#128196;</span>'
                         '<span class="nm">%s</span>'
                         '<span class="meta">%s</span></a>'
                         % (href, esc(f), sz))
        parts.append('</div>')
    parts.append('</div>')
    return page("SmartShare.py · %s" % (os.path.basename(root) or root), "\n".join(parts))


def quote_name(name):
    return quote(name)


def print_qr_block(urls, no_qr):
    if no_qr or not urls:
        return
    try:
        import qrcode
    except ImportError:
        print("QR-коды: pip install qrcode   (или запустите без --no-qr после установки)")
        return
    for u in urls[:4]:
        try:
            qr = qrcode.QRCode(box_size=1, border=1)
            qr.add_data(u)
            qr.make(fit=True)
            print()
            qr.print_ascii(tty=False)
            print("  " + u)
        except Exception:
            print("  " + u)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class ShareHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def __init__(self, request, client_address, server, root):
        self.root = os.path.abspath(root)
        BaseHTTPRequestHandler.__init__(self, request, client_address, server)

    def log_message(self, fmt, *args):
        print("[%s] %s — %s" % (self.log_date_time_string(), self.client_address[0], fmt % args))

    def _safe(self, path):
        target = os.path.realpath(os.path.join(self.root, path.lstrip("/").replace("/", os.sep)))
        root = os.path.realpath(self.root)
        if target == root or target.startswith(root + os.sep):
            if in_allowed(target, root, getattr(self.server, "allowed", None)):
                return target
        return None

    def _send(self, code, ctype, body_bytes):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body_bytes)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body_bytes)

    def _html(self, code, body):
        self._send(code, "text/html; charset=utf-8", body.encode("utf-8"))

    def do_GET(self):
        url = urlsplit(self.path)
        decoded_bytes = unquote_to_bytes(url.path)
        path = unquote(url.path, errors="replace")
        if decoded_bytes != path.encode("utf-8", errors="replace"):
            try:
                path_alt = decoded_bytes.decode("utf-8", errors="replace")
                if path_alt != path:
                    target_alt = self._safe(path_alt)
                    if target_alt is not None and (os.path.isdir(target_alt) or os.path.isfile(target_alt)):
                        path = path_alt
            except Exception:
                pass
        qs = parse_qs(url.query)
        target = self._safe(path)

        if target is None:
            self._html(404, page("404", '<div class="wrap"><header><div class="brand">'
                                        '<h1>' + TITLE + '</h1></div></header>'
                                        '<div class="note">Путь выходит за пределы раздачи или папка не выбрана при запуске.</div></div>'))
            return

        if os.path.isdir(target):
            if not path.endswith("/"):
                self.send_response(301)
                self.send_header("Location", path + "/")
                self.end_headers()
                return
            if "zip" in qs:
                self.send_zip(target)
            elif "q" in qs and qs["q"] and qs["q"][0].strip():
                hits = search_entries(self.root, getattr(self.server, "allowed", None), qs["q"][0].strip())
                self._html(200, search_results_body(qs["q"][0].strip(), hits))
            else:
                self._html(200, listing_body(target, self.root, self.server.ips, self.server.port,
                                             self.server.allowed, self.server.selected_names))
            return

        if os.path.isfile(target):
            self.send_file(target)
            return

        self._html(404, page("404", '<div class="wrap"><header><div class="brand">'
                                    '<h1>' + TITLE + '</h1></div></header>'
                                    '<div class="note">В этой папке его нет.</div></div>'))

    def send_file(self, path):
        try:
            data = open(path, "rb").read()
        except OSError:
            self._html(404, page("404", '<div class="wrap"><header><div class="brand">'
                                        '<h1>' + TITLE + '</h1></div></header>'
                                        '<div class="note">Файл не удалось открыть.</div></div>'))
            return
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        disp = "inline"
        if ctype == "application/octet-stream" or ctype.startswith("application/") or ctype.startswith("audio/") or ctype.startswith("video/"):
            disp = "attachment"
        fname = os.path.basename(path)
        try:
            fname_latin = fname.encode("latin-1", "strict").decode("latin-1")
            disp_value = '%s; filename="%s"' % (disp, esc(fname_latin))
        except UnicodeEncodeError:
            disp_value = '%s; filename*=UTF-8\'\'%s' % (disp, quote(fname))
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", disp_value)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_zip(self, folder):
        buf = io.BytesIO()
        entries = collect_zip_entries(folder, getattr(self.server, "allowed", None), 600)
        for full, arc in entries:
            try:
                zipf = zipfile.ZipFile(buf, "a", zipfile.ZIP_DEFLATED)
                zipf.write(full, arc)
                zipf.close()
            except OSError:
                pass
        name = esc(os.path.basename(folder) or "files")
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Length", str(len(buf.getvalue())))
        self.send_header("Content-Disposition", 'attachment; filename="%s.zip"' % name)
        self.end_headers()
        self.wfile.write(buf.getvalue())


def make_server(port, root, ips, allowed, selected_names):
    srv = Server(("0.0.0.0", port), lambda r, c, s: ShareHandler(r, c, s, root))
    srv.ips = ips
    srv.port = port
    srv.allowed = allowed
    srv.selected_names = selected_names
    return srv


def resolve_config(argv):
    port = DEFAULT_PORT
    root = os.getcwd()
    mode_all = None  # None = интерактивный выбор
    select_text = None
    no_qr = False
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--port", "-p") and i + 1 < len(argv):
            port = int(argv[i + 1]); i += 2
        elif a in ("--root", "-r") and i + 1 < len(argv):
            root = argv[i + 1]; i += 2
        elif a in ("--all", "-a", "--yes", "-y"):
            mode_all = True; i += 1
        elif a in ("--select",) and i + 1 < len(argv):
            mode_all = False; select_text = argv[i + 1]; i += 2
        elif a in ("--no-qr",):
            no_qr = True; i += 1
        elif a.startswith("-"):
            print("Неизвестный ключ: %s (доступны -p порт, -r папка, --all/--yes, --select '1 3-5', --no-qr)" % a)
            return None
        else:
            try:
                port = int(a)
            except ValueError:
                root = a
            i += 1
    if os.path.isdir(TERMUX_SHARED):
        root = TERMUX_SHARED
    elif "--selftest" not in sys.argv:
        print("Предупреждение: %s не найден — раздаётся текущая папка. В Termux выполните termux-setup-storage." % TERMUX_SHARED)
    return {"port": int(port), "root": os.path.abspath(root), "mode_all": mode_all,
            "select_text": select_text, "no_qr": no_qr}


def interactive_choice(names):
    print("Папки для раздачи:")
    for i, n in enumerate(names, 1):
        print("  %d. %s" % (i, n))
    print("Введите номера (1 3 4-6), диапазоны через пробел, «all» — все. Enter = все.")
    sys.stdout.write("Ваш выбор: ")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return None
    idx = parse_choice(line.strip(), names)
    if idx is None:
        return None
    if not idx:
        return list(range(len(names)))
    return idx


def run_selftest():
    fails = []

    names = ["DCIM", "Download", "Music", "Pictures", "Podcasts"]
    if parse_choice("", names) != []:
        fails.append("parse_choice empty")
    if parse_choice("all", names) != [0, 1, 2, 3, 4]:
        fails.append("parse_choice all")
    if parse_choice("1 3 4-5", names) != [0, 2, 3, 4]:
        fails.append("parse_choice ranges")
    if parse_choice("2,5", names) != [1, 4]:
        fails.append("parse_choice comma")
    if parse_choice("99", names) != []:
        fails.append("parse_choice invalid")
    if rus_obj(1) != "" or rus_obj(2) != "а" or rus_obj(5) != "ов" or rus_obj(21) != "":
        fails.append("rus_obj")

    ips = collect_ips()
    if not isinstance(ips, dict) or set(ips.keys()) != {"all", "v4", "v6"}:
        fails.append("collect_ips shape")

    import tempfile
    d = tempfile.mkdtemp()
    d1 = os.path.join(d, "d1"); os.mkdir(d1)
    d2 = os.path.join(d, "d2"); os.mkdir(d2)
    sub = os.path.join(d1, "sub"); os.mkdir(sub)
    open(os.path.join(d1, "a.txt"), "w").write("x")
    open(os.path.join(sub, "глубокий файл ё.txt"), "w").write("deep")
    open(os.path.join(d2, "b.txt"), "w").write("y")
    open(os.path.join(d, "root.txt"), "w").write("z")
    root_real = os.path.realpath(d)

    cfg = resolve_config(["--select", "1", "--root", d])
    if cfg["mode_all"] is not False:
        fails.append("resolve_config select")
    cfg2 = resolve_config(["--all", "--root", d])
    if cfg2["mode_all"] is not True:
        fails.append("resolve_config all")
    cfg3 = resolve_config(["--root", d])
    if cfg3["mode_all"] is not None:
        fails.append("resolve_config default interactive")

    allowed_d1 = [os.path.realpath(d1)]

    # поиск рекурсивный и только в разрешённых путях
    hits = search_entries(d, allowed_d1, "глубокий")
    if not hits:
        fails.append("search recursive unicode")
    if any(os.path.realpath(os.path.join(d, h[0])).startswith(os.path.realpath(d2)) for h in hits):
        fails.append("search isolation")
    hits_upper = search_entries(d, allowed_d1, "A.TXT")
    if not hits_upper:
        fails.append("search casefold")

    if "net" in listing_body(d, d, {"all": ["1.2.3.4"], "v4": ["1.2.3.4"], "v6": []}, 8000, None, []):
        fails.append("listing_body no net block")
    lb = listing_body(d, d, ips, 8000, None, [])
    if "SmartShare.py" not in lb:
        fails.append("listing_body title")
    if "viewport" not in lb or "clamp(" not in lb or "minmax(240px,1fr)" not in lb:
        fails.append("listing_body responsive")
    if GITHUB_URL not in lb:
        fails.append("footer github link")
    if "svg" not in lb:
        fails.append("footer svg")
    if "27.12.2026" in lb:
        fails.append("no date in meta")
    if "padding:8px 10px" not in lb or "align-items:center" not in lb:
        fails.append("fcard padding/align")

    lb_sel = listing_body(d, d, ips, 8000, allowed_d1, ["d1"])
    if "d1" not in lb_sel or "d2" in lb_sel or "root.txt" in lb_sel:
        fails.append("listing_body selected isolation")

    class FakeReq:
        def __init__(self):
            self.root = d
            self.server = type("S", (), {"allowed": allowed_d1})
    h = ShareHandler.__new__(ShareHandler)
    h.root = d
    h.server = type("S", (), {"allowed": allowed_d1})
    if h._safe("/d1/a.txt") is None:
        fails.append("_safe allowed file")
    if h._safe("/d2/b.txt") is not None:
        fails.append("_safe disallowed dir")
    if h._safe("/../etc/passwd") is not None:
        fails.append("_safe traversal")
    h.server = type("S", (), {"allowed": None})
    if h._safe("/d1/a.txt") is None:
        fails.append("_safe all mode")
    if h._safe("/root.txt") is None:
        fails.append("_safe root file all")

    open(os.path.join(d1, "a b.txt"), "w").write("sp")
    h2 = ShareHandler.__new__(ShareHandler)
    s_all = type("S", (), {"allowed": None, "selected_names": [], "ips": {"all": [], "v4": [], "v6": []}, "port": 8000})()
    s_sel = type("S", (), {"allowed": allowed_d1, "selected_names": ["d1"], "ips": {"all": [], "v4": [], "v6": []}, "port": 8000})()
    for srv, enc, expect_ok in ((s_all, "/d1/a%20b.txt", True), (s_all, "/d1/a b.txt", True),
                                (s_sel, "/d2/b%2Etxt", False), (s_sel, "/../etc/passwd", False)):
        h2.root = d
        h2.server = srv
        h2.headers = {}
        h2.request_version = "HTTP/1.0"
        h2.requestline = "GET %s HTTP/1.0" % enc
        h2.client_address = ("127.0.0.1", 54321)
        h2.path = enc
        h2.wfile = io.BytesIO()
        h2.close_connection = False
        h2.do_GET()
        got = h2.wfile.getvalue()
        if expect_ok and not got.startswith(b"HTTP/1.0 200"):
            fails.append("do_GET encoded 200: %s" % enc)
        if not expect_ok and not got.startswith(b"HTTP/1.0 404"):
            fails.append("do_GET encoded 404: %s" % enc)

    zip_buf = io.BytesIO()
    entries = collect_zip_entries(d, allowed_d1, 3)
    if len(entries) > 3:
        fails.append("zip limit")
    if any("d2" in e[1] or "root.txt" in e[1] for e in entries):
        fails.append("zip isolation")

    import contextlib
    out = io.StringIO()
    saved = sys.modules.get("qrcode", "__absent__")
    sys.modules["qrcode"] = None  # import qrcode бросит ImportError
    try:
        with contextlib.redirect_stdout(out):
            print_qr_block(["http://192.168.43.1:8000"], no_qr=False)
    finally:
        if saved == "__absent__":
            sys.modules.pop("qrcode", None)
        else:
            sys.modules["qrcode"] = saved
    if "pip install qrcode" not in out.getvalue():
        fails.append("qr fallback text")
    out2 = io.StringIO()
    with contextlib.redirect_stdout(out2):
        print_qr_block(["http://192.168.43.1:8000"], no_qr=True)
    if out2.getvalue().strip() != "":
        fails.append("qr no_qr empty")

    import shutil
    shutil.rmtree(d)
    if fails:
        print("selftest: FAILED: " + ", ".join(fails))
        return 1
    print("selftest: ALL OK")
    return 0


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    if "--selftest" in argv:
        return run_selftest()
    cfg = resolve_config(argv)
    if cfg is None:
        return 2
    port = cfg["port"]
    root = cfg["root"]
    if not os.path.isdir(root):
        print("Папки нет: %s" % root)
        print("Укажите существующую папку: python share_server.py 8000 /sdcard/Download")
        return 1

    names = []
    try:
        names = sorted([n for n in os.listdir(root) if os.path.isdir(os.path.join(root, n))], key=lambda n: n.lower())
    except OSError:
        pass

    if cfg["mode_all"] is True:
        idx = list(range(len(names)))
    else:
        if cfg["select_text"] is not None:
            idx = parse_choice(cfg["select_text"], names)
        else:
            idx = interactive_choice(names)
        if idx is None or not idx:
            idx = list(range(len(names)))

    selected_names = [names[i] for i in idx if 0 <= i < len(names)]
    allowed = None
    if cfg["mode_all"] is not True and names:
        allowed = [os.path.realpath(os.path.join(root, names[i])) for i in idx if 0 <= i < len(names)]
        if not allowed:
            allowed = None

    ips = collect_ips()
    print("=" * 55)
    print("Раздаётся папка: %s" % root)
    if allowed is not None and selected_names:
        print("Выбраны папки: %s" % ", ".join(selected_names))
    else:
        print("Раздаются все папки этой директории.")
    print("Открыть на любом устройстве в этой же сети:")
    v4_urls = ["http://%s:%d" % (ip, port) for ip in ips.get("v4", [])]
    if v4_urls:
        for u in v4_urls:
            print("  • " + u)
    else:
        print("  http://<IP-телефона>:%d   (IPv4 не найдены — включите Wi-Fi/точку доступа)" % port)
    print_qr_block(v4_urls, cfg["no_qr"])
    print("Остановить сервер: Ctrl+C")
    print("=" * 55)

    try:
        srv = make_server(port, root, ips, allowed, selected_names)
        srv.serve_forever()
    except OSError as e:
        print("Не удалось занять порт %d: %s" % (port, e))
        print("Возможно, порт занят или занят системным брандмауэром. Попробуйте 8080 или 9000.")
        return 1
    except KeyboardInterrupt:
        print("\nОстановлено.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

import collections, platform, re, threading, time
try: import psutil
except: psutil = None
from rich.align import Align
from rich.console import Console, Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
import config
import os
from datetime import datetime
from pathlib import Path
from errors import get_error, legend_items
import server

console = Console(highlight=False)
SAMPLES = collections.deque(maxlen=10)
ETA_EMA = [None]
ETA_ALPHA = 0.1
HISTORY = collections.deque(maxlen=100)
STREAK_TYPE = [None]
STREAK_CNT = [0]
START_TIME = time.time()
DISPLAY_COUNT = [0]

def reset_run_metrics():
    """Reset process-global display telemetry before each independent scrape."""
    global START_TIME
    SAMPLES.clear()
    ETA_EMA[0] = None
    HISTORY.clear()
    STREAK_TYPE[0] = None
    STREAK_CNT[0] = 0
    DISPLAY_COUNT[0] = 0
    START_TIME = time.time()


def _sc(p):
    if p < 25: r, g = 255, int(165 * p / 25)
    elif p < 50: r, g = 255, int(165 + 90 * (p - 25) / 25)
    elif p < 75: r, g = int(255 * (1 - (p - 50) / 25)), 255
    else: r, g = 0, int(255 - 155 * (p - 75) / 25)
    return f"#{r:02x}{g:02x}00"

def _ec(i, t):
    if t <= 0: return "#00f"
    p = i / t
    if p <= 0.05:
        x = p / 0.05
        if x < 0.5: return f"#{int(128*x/0.5):02x}00{int(255-127*x/0.5):02x}"
        return f"#{int(128+127*(x-0.5)/0.5):02x}00{int(128-128*(x-0.5)/0.5):02x}"
    p = (p - 0.05) / 0.95
    if p < 0.25: return f"#ff{int(165*p/0.25):02x}00"
    if p < 0.5: return f"#ff{int(165+90*(p-0.25)/0.25):02x}00"
    if p < 0.75: return f"#{int(255*(1-(p-0.5)/0.25)):02x}ff00"
    return f"#00{int(255-155*(p-0.75)/0.25):02x}00"

SPECTRUM = [(0,255,255,0),(100,0,255,0),(200,0,100,0),(250,0,0,139),(300,0,0,255),
    (400,75,0,130),(500,128,0,128),(600,255,140,0),(700,255,165,0),(800,255,0,0),
    (900,255,255,0),(1000,0,128,128),(1100,238,130,238)]

def _yc(v):
    if v >= SPECTRUM[-1][0]: r,g,b = SPECTRUM[-1][1:]
    else:
        for i in range(len(SPECTRUM)-1):
            if v <= SPECTRUM[i+1][0]:
                lo, hi = SPECTRUM[i], SPECTRUM[i+1]
                t = (v - lo[0]) / (hi[0] - lo[0])
                r = int(lo[1] + (hi[1] - lo[1]) * t)
                g = int(lo[2] + (hi[2] - lo[2]) * t)
                b = int(lo[3] + (hi[3] - lo[3]) * t)
                break
    return f"#{r:02x}{g:02x}{b:02x}"

def _panel(title, info, bs):
    t = Table(show_header=False, box=None, padding=(0,1), expand=True)
    t.add_column(justify="left", style="white", ratio=1)
    for k,v in info: t.add_row(f"[bold]{k}[/]\n{v}")
    return Panel(t, title=f"[bold]{title}[/]", border_style=bs, expand=True)

def _rv(v):
    return "\U0001f4af" if v == 100 else f"{int(v):02d}"

def print_launcher(tasks, proxies, workers, shuffle, ip_score):
    tp = f"~{int((60 / ((config.MIN_DELAY + config.MAX_DELAY) / 2)) * workers)} URLs/min"
    try: _cpu = f"[white]{psutil.cpu_percent()}% / RAM {psutil.virtual_memory().percent}%[/]"
    except: _cpu = "N/A"
    try:
        db_bytes = Path("data/base.db").stat().st_size
        db_size = f"{db_bytes / (1024 * 1024):.1f} MB" if db_bytes >= 1024 * 1024 else f"{db_bytes / 1024:.0f} KB"
    except OSError:
        db_size = "N/A"
    marks = "\n".join(f"{m[1]} {int(m[0])}%" for m in
        [(0,"\U0001f7e5"),(10,"\U0001f534"),(20,"\u2764\ufe0f "),(25,"\U0001f7e7"),
         (35,"\U0001f7e0"),(45,"\U0001f9e1"),(50,"\U0001f7e8"),(60,"\U0001f7e1"),
         (70,"\U0001f49b"),(75,"\U0001f7e9"),(85,"\U0001f7e2"),(95,"\U0001f49a"),(100,"\U0001f49a")])
    legend = chr(10).join(f"{item.icon} {item.code} {item.label}" for item in legend_items())
    mid = Table.grid(expand=True); mid.add_column(ratio=1); mid.add_column(width=14); mid.add_column(width=14)
    top = Table.grid(expand=True); top.add_column(ratio=1); top.add_column(ratio=1); top.add_column(ratio=1)
    top.add_row(
        _panel("\u26a1 PERFORMANCE", [("Concurrency", f"[yellow]{workers} Workers[/]"),
            ("Throughput", f"[green]{tp}[/]"),("Delays", f"[green]{config.MIN_DELAY:g}-{config.MAX_DELAY:g}s[/]"),
            ("Timeout", f"[green]{config.TIMEOUT}s[/]")], "bright_cyan"),
        _panel("\U0001f310 INFRASTRUCTURE", [("Proxy Pool", f"[green]{proxies} Active[/]"),
            ("Proxy Logic", "[magenta]Per-Worker Pool[/]")], "bright_cyan"),
        _panel("\U0001f4cb JOB", [("URLs Queued", f"[yellow]{tasks}[/]"),
            ("Shuffle", f"[green]{'Yes' if shuffle else 'No'}[/]")], "bright_magenta"))
    top.add_row(
        _panel("\U0001f4bb ENVIRONMENT", [("OS", f"[white]{platform.system()}[/]"),
            ("Py Version", f"[white]{platform.python_version()}[/]")], "bright_cyan"),
        _panel("\U0001f4ca SYSTEM HEALTH", [("CPU", _cpu), ("Database", f"[white]{db_size}[/]"),
            ("Uptime", f"[white]{time.strftime('%H:%M:%S', time.gmtime(time.time() - START_TIME))}[/]")], "bright_cyan"),
        _panel("\U0001f6e1\ufe0f SECURITY", [("Auth User", f"[magenta]{config.UI_USER}[/]"),
            ("SSL Check", "[green]Enabled[/]"),("Started", f"[white]{datetime.now().astimezone().strftime('%H:%M:%S')}[/]"), ("IP Reputation", f"[yellow]{'N/A' if ip_score is None else str(ip_score) + '/100'}[/]")], "bright_red"))
    mid.add_row(top, Panel(Text(marks, justify="left"), title="[bold]HEALTH[/]", border_style="white", width=14, height=20),
        Panel(Text(legend, style="white"), title="[bold]ERRORS[/]", border_style="grey58", width=14, height=20))
    console.print(Panel(Group(mid, Panel(Align.center(f"[bold white]User Agent Identity[/]\n[yellow]{config.USER_AGENT}[/]"),
        title="[bold]\U0001f575\ufe0f USER AGENT[/]", border_style="bright_white", expand=True)),
        title="[bold white]\U0001f680 Bonus Scraper Engine v5.0[/]", border_style="bright_white", padding=(1,1)))
    console.print(Panel(Align.center("[bold white]\U0001f4e1 COMMAND DASHBOARD ACTIVE :[/][bold cyan] http://127.0.0.1:8000[/]"),
        border_style="bright_white", style="on blue", padding=(0,1)))
    console.print(Align.center("[bold red]\u25cf[/][bold white] SYSTEM READY [/][bold cyan]PRESS [CTRL+C] TO TERMINATE[/]"))

def update_display(d):
    global STREAK_TYPE, STREAK_CNT
    idx, url = d["index"], d["site_url"].replace("https://","").replace("www.","")
    DISPLAY_COUNT[0] += 1
    display_count = DISPLAY_COUNT[0]
    batch_idx = int(d.get("batch_index", idx))
    worker_number = int(d.get("worker_number", 0))
    msg, total = d["status_message"], d.get("N",0)
    site_new, total_new = int(d.get("site_new_bonuses",0)), int(d.get("total_new_bonuses",0))
    elapsed, nw = d.get("elapsed",0), int(d.get("nw",1))
    SAMPLES.append(elapsed)
    ETA_EMA[0] = elapsed if ETA_EMA[0] is None else (
        ETA_ALPHA * elapsed + (1 - ETA_ALPHA) * ETA_EMA[0]
    )
    est = max(0.0, (total - batch_idx) * (
        ETA_EMA[0] + (config.MIN_DELAY + config.MAX_DELAY) / 2
    ) / max(nw, 1))
    eta_seconds = int(est)
    time_str = f"{eta_seconds // 3600:02d}:{(eta_seconds % 3600) // 60:02d}:{eta_seconds % 60:02d}"
    ok = 1 if msg.startswith("\u2705") or msg == "DONE" else 0
    HISTORY.append(ok)
    if STREAK_TYPE[0] is None or STREAK_TYPE[0] != bool(ok): STREAK_TYPE[0], STREAK_CNT[0] = bool(ok), 1
    else: STREAK_CNT[0] += 1
    r = list(HISTORY)
    r5 = int(sum(r[-5:])/max(len(r[-5:]),1)*100) if r else 0
    r10 = int(sum(r[-10:])/max(len(r[-10:]),1)*100) if len(r)>=10 else r5
    r20 = int(sum(r[-20:])/max(len(r[-20:]),1)*100) if len(r)>=20 else r10
    r50 = int(sum(r[-50:])/max(len(r[-50:]),1)*100) if len(r)>=50 else r20
    r100 = int(sum(r[-100:])/max(len(r[-100:]),1)*100) if len(r)>=100 else r50
    rate = d["successes"]/max(display_count, 1)*100
    yield_v = total_new/max(display_count, 1)*100
    if msg.startswith("✅") or msg == "DONE":
        sfmt, col = "✅ DONE", "bright_green"
    else:
        match = re.search(r"E([A-Za-z0-9]+)", msg)
        if match:
            code = match.group(1)
            definition = get_error(code)
            sfmt = f"{(definition.icon if definition else '❓')} {code:>4} ✖"
            col = "red"
        else:
            sfmt, col = "✖ FAIL", "red"
    username = d.get("account_username", "?")
    if os.environ.get("GOLF_SHOW_USERNAMES", "no") != "yes":
        username = "••••"
    site_total = int(d.get("site_bonuses_gt_zero", 0))
    line = (
        f"[white]{display_count:03d}[/] [bright_cyan]W{worker_number:02d}[/] "
        f"[{col}]{sfmt:<9.9}[/] [{col}]{STREAK_CNT[0]:02d}[/] "
        f"[{_sc(r5)}]{_rv(r5)}[/] [{_sc(r10)}]{_rv(r10)}[/] "
        f"[{_sc(r20)}]{_rv(r20)}[/] [{_sc(r50)}]{_rv(r50)}[/] "
        f"[{_sc(r100)}]{_rv(r100)}[/] [{_sc(rate)}]{int(rate):03d}[/] "
        f"[{_yc(yield_v)}]{yield_v:05.1f}[/] "
        f"💎{site_new:02d}/{site_total:02d}|{total_new:03d} "
        f"#️⃣{d.get('account_id', '?')}:{username} ⏱️ {time_str} 🌐{url}"
    )
    verbosity = os.environ.get("GOLF_VERBOSITY", "med")
    if verbosity == "min":
        line = (
            f"[white]{display_count:03d}[/] [{col}]{sfmt:<9.9}[/] "
            f"💎{site_new:02d}/{site_total:02d}|{total_new:03d} 🌐{url}"
        )
    elif verbosity in ("med", "max") and d.get("error_details"):
        match = re.search(r"E([A-Za-z0-9]+)", msg)
        code = match.group(1) if match else "UNKNOWN"
        limit = 500 if verbosity == "max" else 180
        details = str(d["error_details"]).strip()
        line += f"\n[dim]Additional [{code}] Error Details: {details[:limit]}[/]"
    console.print(line)
    try:
        payload = dict(d)
        if os.environ.get("GOLF_SHOW_USERNAMES", "no") != "yes":
            payload["account_username"] = "••••"
        server.broadcast_event(payload)
    except Exception:
        pass

def print_completion(stats):
    elapsed = time.strftime("%H:%M:%S", time.gmtime(time.time() - START_TIME))
    total = stats["successes"] + stats["failures"]
    rate = (stats["successes"] / total * 100) if total > 0 else 0
    lines = ["[bold green]Scraping Complete[/]",
        f"  [white]Sites Scraped:[/]  [yellow]{total}[/]",
        f"  [white]Successful:[/]    [green]{stats['successes']}[/]",
        f"  [white]Failed:[/]        [red]{stats['failures']}[/]",
        f"  [white]Success Rate:[/]  [cyan]{rate:.1f}%[/]",
        f"  [white]Bonuses Found:[/] [yellow]{stats['total_bonuses']}[/]",
        f"  [white]New Bonuses:[/]   [magenta]{stats['new_bonuses']}[/]",
        f"  [white]Elapsed:[/]       [green]{elapsed}[/]"]
    panel = Panel("\n".join(lines), title="[bold]\U0001f3c1 RESULTS[/]", border_style="green", expand=True)
    console.print()
    console.print(Panel(Align.center(panel), border_style="bright_green", padding=(1, 1)))
    console.print(Align.center("[bold yellow]\u25cf[/][bold white] Dashboard at [bold cyan]http://127.0.0.1:8000[/]"))

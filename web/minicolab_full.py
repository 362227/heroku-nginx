"""迷你 Colab：pip install flask  ->  python minicolab.py  ->  http://127.0.0.1:5000
注意：它能执行任意代码，只在本机使用，不要暴露到公网。"""
import ast, atexit, base64, io, json, mimetypes, multiprocessing as mp
import codecs, os, queue, shutil, signal, subprocess, sys, threading, time, types, uuid
import traceback, stat
from flask import got_request_exception, Flask, Response, jsonify, request

NB = os.path.abspath("notebook.json")


# ---------------- 内核（独立进程） ----------------
def kernel_main(inq, outq, rep):
    cur, callbacks = [None], {}
    ns = {"__name__": "__main__"}

    def emit(t, **kw):
        outq.put({"id": cur[0], "t": t, **kw})

    class Writer(io.TextIOBase):
        encoding = "utf-8"
        def write(self, s):
            if s:
                emit("text", v=str(s))
            return len(s)

    def display(*objs, **_):
        for o in objs:
            if hasattr(o, "savefig"):
                b = io.BytesIO()
                o.savefig(b, format="png", bbox_inches="tight")
                emit("html", v=img_tag(b.getvalue(), "image/png"))
                continue
            for name, kind in (("_repr_html_", ""), ("_repr_svg_", ""),
                               ("_repr_png_", "image/png"), ("_repr_jpeg_", "image/jpeg")):
                f = getattr(o, name, None)
                v = f() if callable(f) and not isinstance(o, type) else None
                if v:
                    emit("html", v=img_tag(v, kind) if kind else v)
                    break
            else:
                print(repr(o))

    def img_tag(data, mime, width=None):
        src = f"data:{mime};base64,{base64.b64encode(data).decode()}"
        return f'<img src="{src}"' + (f' width="{int(width)}"' if width else "") + ">"

    class HTML:
        def __init__(self, data=""): self.data = data
        def _repr_html_(self): return self.data

    class Javascript(HTML):
        def _repr_html_(self): return f"<script>{self.data}</script>"

    class Markdown:
        def __init__(self, data=""): self.data = data
        def __repr__(self): return self.data

    class JSON:
        def __init__(self, data): self.data = data

    class Image(HTML):
        def __init__(self, filename=None, data=None, url=None, width=None, **_):
            if isinstance(filename, str) and filename.startswith("http"):
                url, filename = filename, None
            if url:
                self.data = f'<img src="{url}" width="{width or ""}">'
                return
            if filename:
                with open(filename, "rb") as f:
                    data = f.read()
            mime = mimetypes.guess_type(filename or "")[0] or "image/png"
            self.data = img_tag(data, mime, width)

    def clear_output(wait=False):
        emit("clear", wait=wait)

    def eval_js(code, ignore_result=False, timeout_sec=None):
        n = uuid.uuid4().hex
        emit("js", code=code, n=n)
        while True:
            r = rep.get(timeout=timeout_sec)
            if r["n"] == n:
                if r.get("error"):
                    raise RuntimeError(r["error"])
                return r.get("value")

    def download(path):
        with open(path, "rb") as f:
            b = base64.b64encode(f.read()).decode()
        name = os.path.basename(path)
        emit("html", v=f'<a download="{name}" href="data:application/octet-stream;base64,{b}">下载 {name}</a>')

    def module(name, **kw):
        m = sys.modules[name] = types.ModuleType(name)
        m.__dict__.update(kw)
        return m

    class Widget:
        def __init__(self, value="", **_):
            self.wid, self._v = uuid.uuid4().hex, value

        @property
        def value(self):
            return self._v

        @value.setter
        def value(self, v):
            self._v = v
            emit("widget", wid=self.wid, v=v)

        def _repr_html_(self):
            return f'<div data-wid="{self.wid}">{self._v}</div>'

    module("ipywidgets", HTML=Widget)
    shown = dict(display=display, HTML=HTML, Javascript=Javascript, Image=Image,
                 Markdown=Markdown, JSON=JSON, clear_output=clear_output)
    ipd = module("IPython.display", **shown)
    module("IPython", display=ipd, get_ipython=lambda: None, version_info=(8, 0, 0))
    output = module("google.colab.output", clear=clear_output, eval_js=eval_js,
                    register_callback=lambda n, f: callbacks.__setitem__(n, f),
                    no_vertical_scroll=lambda: emit("noscroll"),
                    setIframeHeight=lambda h=0, *a, **k: emit("height", v=h),
                    enable_custom_widget_manager=lambda: None)
    drive = module("google.colab.drive", mount=lambda *a, **k: print("本地环境无需挂载 Drive，直接用本地路径"))
    files = module("google.colab.files", download=download)
    colab = module("google.colab", output=output, drive=drive, files=files, display=display)
    try:
        import google
    except ImportError:
        google = module("google")
        google.__path__ = []
    google.colab = colab

    def sh(cmd):
        p = subprocess.Popen(cmd, shell=True, executable=shutil.which("bash"), start_new_session=True,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        try:
            while chunk := p.stdout.read(4096):
                print(dec.decode(chunk), end="")
            p.wait()
        except BaseException:  # 中断时结束整组进程
            if os.name != "nt":
                for sig in (signal.SIGINT, signal.SIGKILL):
                    try:
                        os.killpg(p.pid, sig)
                        p.wait(2)
                    except (ProcessLookupError, subprocess.TimeoutExpired):
                        pass
            raise

    def magic(line):
        s = line.lstrip()
        pad = line[:len(line) - len(s)]
        if s.startswith("%cd "):
            return f"{pad}__import__('os').chdir({s[4:].strip()!r})"
        if s.startswith("%pip "):
            return f"{pad}_sh({f'{chr(34)}{sys.executable}{chr(34)} -m pip {s[5:]}'!r})"
        if s.startswith("!"):
            return f"{pad}_sh({s[1:]!r})"
        return line

    ns.update(display=display, _sh=sh)
    os.environ["MPLBACKEND"] = "Agg"
    sys.stdout = sys.stderr = Writer()

    def show_figs():
        plt = sys.modules.get("matplotlib.pyplot")
        if plt:
            for n in plt.get_fignums():
                display(plt.figure(n))
            plt.close("all")

    while True:
        try:
            task = inq.get()
            cur[0] = task["id"]
            try:
                plt = sys.modules.get("matplotlib.pyplot")
                if plt:
                    plt.show = lambda *a, **k: show_figs()
                if "name" in task:  # JS 调用 Python 回调
                    r = callbacks[task["name"]](*task.get("args", []), **task.get("kwargs", {}))
                    emit("ret", v=r.data if isinstance(r, JSON) else None if r is None else repr(r))
                else:
                    src = "\n".join(map(magic, task["code"].split("\n")))
                    tree = ast.parse(src)
                    last = None
                    if tree.body and isinstance(tree.body[-1], ast.Expr) and not src.rstrip().endswith(";"):
                        last = ast.Expression(tree.body.pop().value)
                    exec(compile(tree, "<cell>", "exec"), ns)
                    if last:
                        value = eval(compile(last, "<cell>", "eval"), ns)
                        if value is not None:
                            display(value)
                show_figs()
            except BaseException as e:
                import traceback
                tb = e.__traceback__.tb_next if e.__traceback__ else None
                emit("text", v="".join(traceback.format_exception(type(e), e, tb)))
                emit("error")
            emit("done")
        except KeyboardInterrupt:
            emit("done")


# ---------------- Web 服务 ----------------
app = Flask(__name__)
ctx = mp.get_context("spawn")
K, klock, savelock, loglock = None, threading.Lock(), threading.Lock(), threading.Lock()
# 输出和运行状态存在服务端，刷新页面后原样恢复
LOG, RET, TASKS, busy = {}, {}, queue.Queue(), False
VER, vcv = [0], threading.Condition()  # 任何输出/状态变化都 bump，/api/sync 长轮询据此立刻返回


def bump():
    with vcv:
        VER[0] += 1
        vcv.notify_all()


def kernel():
    global K
    with klock:
        if K is None or not K[0].is_alive():
            qs = ctx.Queue(), ctx.Queue(), ctx.Queue()
            p = ctx.Process(target=kernel_main, args=qs)
            p.start()
            note(f"启动内核 PID {p.pid}")
            local = queue.Queue()

            def relay(src=qs[1]):  # 单独线程读管道：内核被杀时就算卡住，也不影响后续任务
                while True:
                    try:
                        local.put(src.get())
                    except Exception:
                        return

            threading.Thread(target=relay, daemon=True).start()
            K = (p, qs[0], local, qs[2])
        return K


def kill():
    if K and K[0].is_alive():
        if os.name == "nt":  # 连同子进程一起结束
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(K[0].pid)], capture_output=True)
        elif busy:  # 先中断，让内核结束 ! 命令
            os.kill(K[0].pid, signal.SIGINT)
            time.sleep(2.5)
        K[0].kill()
        K[0].join(2)


def new_log():
    return dict(gen=uuid.uuid4().hex, ev=[], read=0, size=0, cut=0, clear=False,
                failed=False, status="done", t0=0, t1=0, dead=False)


def wipe(job):
    job["ev"][:] = [{"t": "nop"}] * len(job["ev"])
    job["size"] = 0


def add(job, ev):
    _add(job, ev)
    bump()


def _add(job, ev):
    with loglock:
        t, a = ev["t"], job["ev"]
        if t == "clear":
            if ev.get("wait"):
                job["clear"] = True
                return
            wipe(job)
        elif t in ("text", "html") and job["clear"]:
            job["clear"] = False
            wipe(job)
            a.append({"t": "clear"})
        elif t == "widget":
            a[:] = [{"t": "nop"} if x.get("wid") == ev["wid"] else x for x in a]
        elif t == "error":
            job["failed"] = True
        if t == "text":
            ev["v"] = ev["v"][-200000:]
            job["size"] += len(ev["v"])
        # 只合并浏览器还没读走的文本
        if t == "text" and len(a) > job["read"] and a[-1]["t"] == "text" and len(a[-1]["v"]) < 100000:
            a[-1] = {"t": "text", "v": a[-1]["v"] + ev["v"]}
        else:
            a.append(ev)
        while job["size"] > 1000000 and job["cut"] < len(a) - 1:
            x = a[job["cut"]]
            if x["t"] == "text":
                job["size"] -= len(x["v"])
                a[job["cut"]] = {"t": "nop"}
            job["cut"] += 1


def worker():
    global busy
    while True:
        task, job = TASKS.get()
        if job["dead"]:
            continue
        busy = True
        with loglock:
            if "code" in task:
                job.update(new_log())
            job.update(status="running", t0=time.time(), failed=False)
        bump()
        CUR.update(job=job, brief=task["brief"], t0=time.time(), last=time.time())
        note("开始：" + task["brief"])
        p, inq, outq, _ = kernel()
        inq.put(task)
        while True:
            try:
                ev = outq.get(timeout=0.2)
            except queue.Empty:
                if p.is_alive():
                    continue
                add(job, {"t": "text", "v": "\n内核已停止，变量已清空\n"})
                job["failed"] = True
                break
            if ev.pop("id") != task["id"]:
                continue
            CUR["last"] = time.time()
            if ev["t"] == "done":
                break
            if ev["t"] == "ret":
                RET[task["id"]] = ev["v"]
            else:
                add(job, ev)
        if "name" in task:
            RET.setdefault(task["id"], None)
        job.update(status="error" if job["failed"] else "done", t1=time.time())
        busy = False
        bump()
        note(("出错：" if job["failed"] else "结束：") + task["brief"])
        CUR.clear()


def enqueue(task):
    cid = task.pop("cid")
    task["id"] = uuid.uuid4().hex
    with loglock:
        job = LOG.setdefault(cid, new_log())
        if job["status"] != "running":
            job["status"] = "queued"
    task["brief"] = next((x for x in task.get("code", task.get("name", "")).split("\n") if x.strip()), "")[:80]
    note("排队：" + task["brief"])
    TASKS.put((task, job))
    bump()
    return jsonify(id=task["id"])


@app.post("/api/run")
def run():
    return enqueue(request.get_json())


@app.post("/api/invoke")
def invoke():
    return enqueue(request.get_json())


@app.post("/api/result")
def result():
    i = request.get_json()["id"]
    return jsonify(done=i in RET, v=RET.pop(i, None))


# ---------------- 运行日志 ----------------
LINES, CUR = [], {}


def note(msg):
    LINES.append(time.strftime("%H:%M:%S ") + msg)
    del LINES[:-300]


got_request_exception.connect(lambda s, exception, **k: note(f"接口出错 {request.path}：{exception!r}"), app, weak=False)


def guarded():  # 执行线程出错时记录并恢复，避免永远排队
    global busy
    while True:
        try:
            worker()
        except Exception:
            note("执行线程出错，已恢复：\n" + traceback.format_exc())
            if CUR:
                CUR["job"]["status"] = "error"
            CUR.clear()
            busy = False
            time.sleep(1)


def child_procs(root):
    try:
        out = subprocess.run(["ps", "-eo", "pid=,ppid=,etime=,args="], capture_output=True,
                             text=True, errors="replace", timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    rows = [line.split(None, 3) for line in out.splitlines()]
    ids, found = {str(root)}, []
    for _ in range(6):
        for r in rows:
            if len(r) == 4 and r[1] in ids and r[0] not in ids:
                ids.add(r[0])
                found.append(f"  子进程 {r[0]}（{r[2]}）{r[3][:150]}")
    return found


@app.post("/api/log")
def logs():
    request.get_json()
    cur, now = dict(CUR), time.time()
    alive = bool(K and K[0].is_alive())
    out = [f"内核：PID {K[0].pid}" if alive else "内核：未启动"]
    if cur:
        out.append(f"正在执行 {now - cur['t0']:.0f} 秒（最近一次输出在 {now - cur['last']:.0f} 秒前）：{cur['brief']}")
    else:
        out.append("当前没有任务在执行")
    out += [f"排队中：{t['brief']}" for t, j in list(TASKS.queue) if not j["dead"]]
    if alive:
        out += child_procs(K[0].pid)
    return jsonify(text="\n".join(out + ["", "---- 记录（新的在上） ----"] + LINES[::-1]))


@app.post("/api/sync")
def sync():
    body = request.get_json()
    for m in body["input"]:
        term_input(m)
    with vcv:  # 长轮询：有新变化立刻返回，最多挂 25 秒
        vcv.wait_for(lambda: VER[0] != body.get("ver", -1), 25)
        ver = VER[0]
    cur, out = body["cells"], {}
    with loglock:
        for cid, j in LOG.items():
            gen, n = cur.get(cid) or (None, 0)
            if gen != j["gen"]:
                n = 0
            j["read"] = len(j["ev"])
            end = j["t1"] if j["status"] in ("done", "error") else time.time()
            out[cid] = dict(gen=j["gen"], n=j["read"], ev=j["ev"][n:], status=j["status"],
                            secs=max(0, end - j["t0"]) if j["t0"] else 0)
    return jsonify(cells=out, terms=term_output(body["pos"], bool(body["input"])), ver=ver)


@app.post("/api/clear")
def clear():
    d = request.get_json()
    with loglock:
        job = LOG.get(d["cid"])
        if job:
            job.update(gen=uuid.uuid4().hex, ev=[], read=0, size=0, cut=0)
            if d.get("dead"):
                job["dead"] = True
                del LOG[d["cid"]]
    bump()
    return jsonify(ok=True)


@app.post("/api/reply")
def reply():
    d = request.get_json()
    kernel()[3].put(d)
    with loglock:  # 已回答的 JS 调用，刷新后不再执行
        for job in LOG.values():
            job["ev"][:] = [{"t": "nop"} if x.get("n") == d["n"] else x for x in job["ev"]]
    bump()
    return jsonify(ok=True)


@app.post("/api/<any(stop,restart):what>")
def stop(what):
    request.get_json()
    note("收到中断" if what == "stop" else "收到重启内核")
    while not TASKS.empty():
        try:
            task, job = TASKS.get_nowait()
        except queue.Empty:
            break
        job["status"] = "cancel"
        if "name" in task:
            RET[task["id"]] = None
    if what == "stop" and os.name != "nt" and busy:
        os.kill(kernel()[0].pid, signal.SIGINT)
    else:
        kill()
    bump()
    return jsonify(ok=True)


# ---------------- 终端（最多 3 个，刷新后继续） ----------------
TERMS, tcond = [], threading.Condition()


def shell():
    if os.name == "nt":
        from winpty import PtyProcess
        p = PtyProcess.spawn("powershell.exe")
        return dict(read=p.read, write=p.write, size=p.setwinsize, close=lambda: p.terminate(True))
    import fcntl, pty, struct, termios
    pid, fd = pty.fork()
    if pid == 0:
        try:
            os.closerange(3, 1024)
            sh_path = os.environ.get("SHELL") or shutil.which("bash") or "/bin/sh"
            os.environ["TERM"] = "xterm-256color"
            os.execv(sh_path, [sh_path, "-i"])
        finally:
            os._exit(1)
    dec = codecs.getincrementaldecoder("utf-8")("replace")

    def read():
        b = os.read(fd, 4096)
        if not b:
            raise EOFError
        return dec.decode(b)

    def write(text):
        b = text.encode()
        while b:
            b = b[os.write(fd, b):]

    def size(r, c):
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", r, c, 0, 0))

    def close():
        os.close(fd)
        os.waitpid(pid, 0)

    return dict(read=read, write=write, size=size, close=close)


def pump_term(t):
    while True:
        try:
            out = t["read"]()
        except (EOFError, OSError):
            time.sleep(1)
            t["close"]()
            t.update(shell())
            out = "\r\n[shell 已退出，已重新启动]\r\n"
        with tcond:
            t["buf"] = (t["buf"] + out)[-200000:]
            t["end"] += len(out)
            tcond.notify_all()
        bump()


def term_input(m):
    if m["i"] < len(TERMS):
        t = TERMS[m["i"]]
        if "data" in m:
            t["write"](m["data"])
        else:
            t["size"](m["rows"], m["cols"])


def term_output(pos, typed):
    with tcond:
        if typed:
            tcond.wait(0.05)  # 稍等回显，一次带回
        out = []
        for i, t in enumerate(TERMS):
            n = t["end"] - (pos[i] if i < len(pos) else 0)
            out.append(dict(end=t["end"], data=t["buf"][-n:] if n > 0 else ""))
    return out


@app.post("/api/term/new")
def term_new():
    request.get_json()
    with tcond:
        if len(TERMS) < 3:
            try:
                t = dict(buf="", end=0, **shell())
            except Exception as e:
                return jsonify(error=f"无法启动终端：{e}（Windows 需先 pip install pywinpty）")
            TERMS.append(t)
            threading.Thread(target=pump_term, args=(t,), daemon=True).start()
            tcond.notify_all()
        return jsonify(n=len(TERMS))


@app.post("/api/term/read")
def term_read():
    pos = request.get_json()["pos"]
    with tcond:
        tcond.wait_for(lambda: any(i >= len(pos) or t["end"] > pos[i] for i, t in enumerate(TERMS)), 20)
        out = []
        for i, t in enumerate(TERMS):
            n = t["end"] - (pos[i] if i < len(pos) else 0)
            out.append(dict(end=t["end"], data=t["buf"][-n:] if n > 0 else ""))
    return jsonify(terms=out)


@app.post("/api/term/write")
def term_write():
    d = request.get_json()
    t = TERMS[d["i"]]
    if "data" in d:
        t["write"](d["data"])
    else:
        t["size"](d["rows"], d["cols"])
    return jsonify(ok=True)


# ---------------- 文件管理 ----------------
def free_name(p):
    base, ext = os.path.splitext(p) if os.path.isfile(p) else (p, "")
    q, n = p, 1
    while os.path.lexists(q):
        q, n = f"{base} ({n}){ext}", n + 1
    return q


def rmtree(p):
    def onexc(func, path, exc):  # Windows 下只读文件删不掉，改权限后重试
        os.chmod(path, stat.S_IWRITE)
        func(path)
    if sys.version_info >= (3, 12):
        shutil.rmtree(p, onexc=onexc)
    else:
        shutil.rmtree(p, onerror=lambda f, q, e: onexc(f, q, e))


def protected(p):
    """返回不能删除的原因；可以删除则返回 None"""
    if os.path.dirname(p) == p:
        return "不能删除根目录"
    norm = lambda x: os.path.join(os.path.normcase(os.path.realpath(x)), "")
    if norm(p) == norm(os.path.expanduser("~")):
        return "不能删除用户主目录"
    for keep in (os.path.dirname(NB), os.path.dirname(os.path.abspath(__file__))):
        if norm(keep).startswith(norm(p)) and not os.path.islink(p):
            return "这是程序/笔记本所在目录（或其上级），不能删除"
    return None


@app.post("/api/fs")
def fs():
    d = request.get_json()
    path = os.path.abspath(os.path.expanduser(d.get("path") or "."))
    extra = {}
    try:
        if d["op"] == "mkdir":
            os.mkdir(os.path.join(path, d["name"]))
        elif d["op"] == "rename":
            name = d.get("name") or ""
            if not name.strip() or name in (".", "..") or any(c in name for c in ("/", "\\", "\0")):
                raise ValueError("名称无效：不能为空，也不能包含 / 或 \\")
            if not os.path.lexists(path):
                raise ValueError("文件不存在，可能已被移动或删除")
            new = os.path.join(os.path.dirname(path), name)
            if os.path.lexists(new) and not os.path.samestat(os.lstat(path), os.lstat(new)):
                raise ValueError("已存在同名的文件或文件夹：" + name)
            os.rename(path, new)
            extra["new"] = new
            path = os.path.dirname(path)  # 之后列出它所在的目录
        elif d["op"] == "delete":
            done, errs = 0, []
            for s in d["src"]:
                p = os.path.abspath(s)
                try:
                    why = protected(p)
                    if why:
                        raise ValueError(why)
                    if os.path.islink(p) or os.path.isfile(p):
                        os.unlink(p)  # 符号链接只删链接本身，不会动它指向的内容
                    elif os.path.isdir(p):
                        rmtree(p)
                    else:
                        raise FileNotFoundError("不存在")
                    done += 1
                except (OSError, ValueError) as e:
                    errs.append("%s：%s" % (os.path.basename(p) or p, e))
            if errs:
                raise ValueError("已删除 %d 项，失败 %d 项 — %s" % (done, len(errs), "；".join(errs[:3])))
        elif d["op"] in ("copy", "move"):
            if not os.path.isdir(path):
                raise ValueError("目标文件夹不存在")
            for src in d["src"]:
                if d["op"] == "move" and os.path.dirname(src) == path:
                    continue
                folder = os.path.isdir(src) and not os.path.islink(src)
                if folder and os.path.join(os.path.realpath(path), "").startswith(os.path.join(os.path.realpath(src), "")):
                    raise ValueError("不能把文件夹放进它自己里面")
                dst = free_name(os.path.join(path, os.path.basename(src)))
                if d["op"] == "move":
                    shutil.move(src, dst)
                elif folder:
                    shutil.copytree(src, dst, symlinks=True)
                else:
                    shutil.copy2(src, dst, follow_symlinks=False)
        items = []
        with os.scandir(path) as it:
            for e in it:
                try:
                    isdir = e.is_dir()
                    size = 0 if isdir else e.stat().st_size
                except OSError:
                    isdir, size = False, 0
                items.append(dict(name=e.name, path=e.path, dir=isdir, size=size))
        items.sort(key=lambda x: (not x["dir"], x["name"].lower()))
        return jsonify(path=path, parent=os.path.dirname(path), items=items, sep=os.sep, **extra)
    except (OSError, ValueError) as e:
        return jsonify(error=str(e), sep=os.sep)


@app.route("/api/notebook", methods=["GET", "POST"])
def notebook():
    with savelock:
        if request.method == "POST":
            data = request.get_json()
            if request.args.get("backup") and os.path.exists(NB):
                os.replace(NB, NB + ".bak")
            with open(NB + ".tmp", "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(NB + ".tmp", NB)
            return jsonify(ok=True)
        if not os.path.exists(NB):
            return jsonify(cells=[], h=300, n=50)
        with open(NB, encoding="utf-8") as f:
            return jsonify(json.load(f))


@app.get("/")
def index():
    return PAGE


PAGE = r"""<!doctype html><meta charset="utf-8"><title>Mini Colab</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.16/codemirror.min.css">
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.16/codemirror.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.16/mode/python/python.min.js"></script>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@xterm/xterm@5.5.0/css/xterm.css">
<script src="https://cdn.jsdelivr.net/npm/@xterm/xterm@5.5.0/lib/xterm.js"></script>
<script src="https://cdn.jsdelivr.net/npm/@xterm/addon-fit@0.10.0/lib/addon-fit.js"></script>
<style>
body{margin:0;font:14px system-ui,sans-serif;background:#fff;color:#202124}
header{position:sticky;top:0;z-index:9;background:#f8f9fa;border-bottom:1px solid #ddd;padding:8px 16px;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
main{padding:12px 16px 80px}button,input,select{font:inherit;padding:3px 8px}input[type=number]{width:80px}
.cell{display:flex;gap:8px;margin-bottom:14px;border:1px solid #ddd;border-radius:8px;padding:8px}
.play{width:36px;height:36px;border-radius:50%;border:0;background:#3c4043;color:#fff;cursor:pointer}
.busy .play{background:#e8710a;animation:spin 1s linear infinite;border:3px solid #fff;border-top-color:#e8710a;outline:2px solid #e8710a}
@keyframes spin{to{transform:rotate(360deg)}}.state{margin-right:auto;color:#5f6368}
textarea{box-sizing:border-box;width:100%;font:13px monospace;border:0;background:#f7f7f7;white-space:pre;tab-size:4}.failed{border-color:#d93025}.body{flex:1;min-width:0}
.tools{display:flex;gap:6px;justify-content:flex-end;flex-wrap:wrap;margin-bottom:4px}
.edit{display:flex;gap:8px;flex-direction:column}.form{order:-1;max-width:700px}.CodeMirror-scroll{max-height:420px}.code{min-width:0;background:#f7f7f7}
.CodeMirror{height:auto;background:#f7f7f7}.form:empty,.hide{display:none}
.form label{display:flex;gap:8px;align-items:center;margin:6px 0}
.out{overflow:auto;margin-top:6px}.out pre{margin:0;white-space:pre-wrap;word-break:break-all}
#dock{position:fixed;left:8px;bottom:8px;z-index:1000;display:flex;gap:6px;flex-wrap:wrap}
#dock button{background:#fff;border:1px solid #bbb;border-radius:6px;box-shadow:0 2px 6px #0003;cursor:pointer}
#dock button.on{background:#3c4043;color:#fff}
.win{position:fixed;display:flex;flex-direction:column;background:#fff;border:1px solid #999;border-radius:8px;box-shadow:0 8px 30px #0004;resize:both;overflow:hidden;min-width:300px;min-height:200px;max-width:100vw;max-height:calc(100vh - 50px)}
.win.hide{display:none}
.title{display:flex;justify-content:space-between;padding:4px 8px;background:#f1f3f4;cursor:move;user-select:none;touch-action:none}
.wbody{flex:1;min-height:0;display:flex;flex-direction:column}
.bar{display:flex;gap:4px;flex-wrap:wrap;padding:6px}.bar input{flex:1}
.list{flex:1;overflow:auto;user-select:none}
.row{display:flex;gap:8px;padding:3px 10px;cursor:pointer}.row span{flex:1;word-break:break-all}.row:hover{background:#eef3fd}
.term{flex:1;min-height:0;background:#000;padding:4px}
#side{position:fixed;left:0;top:var(--top,48px);bottom:44px;width:280px;min-width:220px;max-width:80vw;display:flex;flex-direction:column;background:#f1f3f9;border-right:1px solid #ddd;resize:horizontal;overflow:hidden;z-index:8}
#side.hide,#side .hide{display:none}
body.sided main{margin-left:var(--side,280px)}
@media(max-width:700px){body.sided main{margin-left:0}}
.tabs{display:flex}.tabs button{flex:1;border:0;border-bottom:2px solid transparent;background:none;padding:8px;cursor:pointer}
.tabs button.on{border-color:#1a73e8;color:#1a73e8}
.pane{flex:1;min-height:0;display:flex;flex-direction:column}
#side .bar input{min-width:0}
.row.sel,.toc.sel{background:#d2e3fc}.over{outline:2px dashed #1a73e8;outline-offset:-2px}
.into{border:0;background:none;color:#1a73e8;cursor:pointer;padding:0;white-space:nowrap}
.toc{padding:7px 12px;cursor:pointer;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.mark{flex:0 1 220px;min-width:100px}
#logbtn{position:fixed;right:8px;bottom:8px;z-index:1000;cursor:pointer}
#logbox{position:fixed;right:8px;bottom:44px;z-index:999;width:min(640px,90vw);height:50vh;overflow:auto;background:#fff;border:1px solid #999;border-radius:8px;padding:8px;box-shadow:0 8px 30px #0004}
#logbox pre{white-space:pre-wrap;word-break:break-all;margin:6px 0 0;font-size:12px}
</style>
<aside id="side"></aside><header><button id="tg">☰ 侧栏</button><b>Mini Colab</b><button id="add">＋ 代码单元格</button><button id="all">全部运行</button>
<button id="stop">中断</button><button id="restart">重启内核</button>
<label>输出高度 <input id="gh" type="number" min="0"> px</label>
<label>只显示最后 <input id="gn" type="number" min="0"> 行</label>
<label>导入 <input id="imp" type="file" accept=".json,.ipynb"></label>
<button id="exp">导出 JSON</button><span id="st"></span></header><main id="main"></main><div id="dock"></div>
<script>
const $=s=>document.querySelector(s), main=$('#main');
let nb={cells:[],h:300,n:50}, ui=new Map(), timer, chain=Promise.resolve(), epoch=0, active;
const el=(tag,props={},...kids)=>{const e=Object.assign(document.createElement(tag),props);e.append(...kids);return e};
const post=(url,data={})=>fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
const snapshot=()=>({cells:nb.cells.map(c=>({id:c.id,title:c.title,hide:c.hide,code:c.code,h:c.h,n:c.n})),h:nb.h,n:nb.n});
async function save(q=''){try{const r=await post('api/notebook'+q,snapshot());$('#st').textContent=r.ok?'已保存':'保存失败'}catch{$('#st').textContent='保存失败'}}
function dirty(){$('#st').textContent='保存中…';clearTimeout(timer);timer=setTimeout(save,400);toc()}

window.onerror=m=>{$('#st').textContent='页面出错：'+m};
function makeEditor(host,value,go){
  if(window.CodeMirror)return CodeMirror(host,{value,mode:'python',lineNumbers:true,indentUnit:4,viewportMargin:Infinity,
    extraKeys:{'Shift-Enter':go,'Ctrl-Enter':go,
      Tab:cm=>cm.execCommand(cm.somethingSelected()?'indentMore':'insertSoftTab')}});
  const t=el('textarea',{value,spellcheck:false}); host.append(t); let changed=()=>{};
  const fit=()=>t.rows=Math.min(22,Math.max(3,t.value.split('\n').length)), edit=()=>{fit();changed()}; fit();
  t.oninput=edit;
  t.onkeydown=e=>{
    if(e.key=='Enter'&&(e.shiftKey||e.ctrlKey)){e.preventDefault();go()}
    else if(e.key=='Tab'){e.preventDefault();t.setRangeText('    ',t.selectionStart,t.selectionEnd,'end');edit()}};
  return {getValue:()=>t.value,getLine:i=>t.value.split('\n')[i],refresh(){},on:(_,f)=>changed=f,
    replaceRange:(v,from)=>{const a=t.value.split('\n');a[from.line]=v;t.value=a.join('\n');edit()}};
}

// ---- #@param 表单 ----
const PARAM=/^(\s*)([\p{L}_][\p{L}\p{N}\p{M}_.]*)(\s*=\s*)(.*?)(\s*#\s*@param\b)(.*)$/u;
const unq=s=>{s=s.trim();if(!/^(".*"|'.*')$/.test(s))return s;const b=s.slice(1,-1);
  try{return JSON.parse(s[0]=='"'?s:'"'+b.replace(/"/g,'\\"')+'"')}catch{return b}};
function parseSpec(s){
  const m=s.match(/^\s*(\[.*\])?\s*(\{.*\})?/), o={};
  for(const x of (m[2]||'').matchAll(/([\w-]+)["']?\s*:\s*("[^"]*"|'[^']*'|[^,}]+)/g))o[x[1]]=unq(x[2]);
  const list=m[1]&&(m[1].slice(1,-1).match(/"(\\.|[^"\\])*"|'(\\.|[^'\\])*'|[^,\s][^,]*/g)||[]);
  return {o,list};
}
function buildForm(c){
  const u=ui.get(c), lines=c.code.split('\n'); u.form.replaceChildren();
  let formMode=false, auto=false;
  lines.forEach((line,i)=>{
    let t=line.match(/^\s*#\s*@(title|markdown)\s?(.*)$/);
    if(t){
      const opt=t[2].match(/\{.*\}\s*$/)?.[0]||'';
      if(/display-mode\s*:\s*["']form/.test(opt))formMode=true;
      if(/run\s*:\s*["']auto/.test(opt))auto=true;
      const text=t[2].replace(opt,''), h=text.match(/^(#+)\s*(.*)/);
      u.form.append(el(t[1]=='title'?'h3':h?'h'+Math.min(h[1].length+1,6):'div',{textContent:h?h[2]:text}));
      return;
    }
    const m=line.match(PARAM); if(!m)return;
    const [,pad,name,eq,raw,tag,rest]=m, {o,list}=parseSpec(rest), val=unq(raw);
    const quoted=o.type!='raw'&&(o.type=='string'||o.type=='date'||/^["']/.test(raw));
    const lit=v=>quoted?JSON.stringify(v):v;
    const set=v=>{u.cm.replaceRange(pad+name+eq+v+tag+rest,{line:i,ch:0},{line:i,ch:u.cm.getLine(i).length});
      if(auto||o.run=='auto')run(c)};
    let w, extra='';
    if(list){
      const vals=list.map(unq); if(!vals.includes(val))vals.push(val);
      w=el('select',{},...vals.map(v=>el('option',{value:v,textContent:v})));
      const custom=o['allow-input']=='true';
      if(custom)w.append(el('option',{value:'\0',textContent:'自定义…'}));
      w.value=val;
      w.onchange=()=>{let v=w.value;if(custom&&v=='\0'){v=prompt('输入值',val);if(v===null){w.value=val;return}}set(lit(v))};
    }else if(o.type=='boolean'){
      w=el('input',{type:'checkbox',checked:val=='True'});w.onchange=()=>set(w.checked?'True':'False');
    }else{
      const type={slider:'range',integer:'number',number:'number',date:'date'}[o.type]||'text';
      w=el('input',{type,placeholder:o.placeholder||''});
      if(o.type=='slider'){w.min=o.min??0;w.max=o.max??100;w.step=o.step??1;
        extra=el('span',{textContent:val});w.oninput=()=>extra.textContent=w.value}
      if(o.type=='number')w.step='any';
      w.value=val;
      w.onchange=()=>{if(w.value===''&&!quoted)return;set(lit(w.value))};
    }
    u.form.append(el('label',{},name,w,extra));
  });
  if(formMode!==u.formMode){u.formMode=formMode;u.code.classList.toggle('hide',formMode)}
}

// ---- 输出 ----
function limits(c){const u=ui.get(c), h=c.h??u.maxH??nb.h, n=c.n??nb.n;
  u.out.style.maxHeight=h&&!u.noscroll?h+'px':'none'; return n}
// 处理 \r（进度条覆盖）：线性时间。原来的 /[^\n]*\r(?=[^\n])/g 在长单行上是 O(n²)，会卡死页面主线程
function foldCR(raw){
  const s=raw.replace(/\r\n/g,'\n');
  if(s.indexOf('\r')<0)return s;
  return s.split('\n').map(l=>{const k=l.length>1?l.lastIndexOf('\r',l.length-2):-1;return k>=0?l.slice(k+1):l}).join('\n');
}
function paint(c){
  const u=ui.get(c), n=limits(c); u.pending=false;
  for(const p of u.out.querySelectorAll('pre')){
    let s=foldCR(p.raw);
    if(n){const a=s.split('\n'), end=s.endsWith('\n')?1:0;
      if(a.length-end>n)s=a.slice(-n-end).join('\n')}
    p.raw=s; p.textContent=s;
  }
  u.out.scrollTop=u.out.scrollHeight;
}
function scripts(d){for(const old of d.querySelectorAll('script')){
  const s=el('script',{textContent:old.textContent});
  for(const a of old.attributes)s.setAttribute(a.name,a.value);
  old.replaceWith(s)}}
function handle(c,e){
  const u=ui.get(c); if(!u)return;
  if(e.t=='clear')u.out.replaceChildren();
  if(e.t=='text'){
    let p=u.out.lastElementChild;
    if(p?.tagName!='PRE'){p=el('pre');p.raw='';u.out.append(p)}
    p.raw+=e.v;
    if(!u.pending){u.pending=true;requestAnimationFrame(()=>paint(c));setTimeout(()=>u.pending&&paint(c),80)}
  }else if(e.t=='html'){
    const d=el('div',{innerHTML:e.v}); u.out.append(d); active=c;
    scripts(d); u.out.scrollTop=u.out.scrollHeight;
  }else if(e.t=='widget'){
    for(const d of u.out.querySelectorAll('[data-wid="'+e.wid+'"]')){d.innerHTML=e.v;scripts(d)}
  }else if(e.t=='error')u.box.classList.add('failed');
  else if(e.t=='noscroll'){u.noscroll=true;limits(c)}
  else if(e.t=='height'){u.out.style.minHeight=e.v+'px'}
  else if(e.t=='js')(async()=>{
    let r={n:e.n};
    try{r.value=await (0,eval)(e.code)}catch(x){r.error=String(x)}
    post('api/reply',r);
  })();
}
const outbox=[], termPos=[]; let wake=()=>{};
const cursors={}, sleep=ms=>new Promise(f=>setTimeout(f,ms)), uid=()=>Math.random().toString(36).slice(2,10);
const LABEL={queued:'排队中',running:'运行中',done:'完成',error:'出错',cancel:'已取消'};
async function syncLoop(){
  for(let first=true,ver=-1;;){
    let wait=0;
    try{
      const res=await (await post('api/sync',{cells:cursors,pos:termPos,input:outbox.splice(0),ver})).json(), data=res.cells; ver=res.ver;
      for(const c of nb.cells){
        const d=data[c.id], u=ui.get(c); if(!d||!u)continue;
        if(cursors[c.id]?.[0]!==d.gen){u.out.replaceChildren();u.out.style.minHeight='';u.noscroll=false;limits(c)}
        cursors[c.id]=[d.gen,d.n];
        d.ev.forEach(e=>handle(c,e));
        u.box.classList.toggle('busy',d.status=='running');
        u.box.classList.toggle('failed',d.status=='error');
        u.running=d.status=='running'; if(u.running)u.t0=performance.now()-d.secs*1000;
        u.state.textContent=LABEL[d.status]+(d.secs&&d.status!='queued'?' '+d.secs.toFixed(1)+' 秒':'');
      }
      res.terms.forEach((t,i)=>{if(!terms[i])addTerm(i);terms[i].xt.write(t.data);termPos[i]=t.end;});
      if(first){first=false;requestAnimationFrame(()=>scrollTo(0,+sessionStorage.y||0))}
    }catch(x){console.error(x);wait=1000}
    if(wait)await sleep(wait);
  }
}
setInterval(()=>{for(const c of nb.cells){const u=ui.get(c);if(u?.running)u.state.textContent=LABEL.running+' '+((performance.now()-u.t0)/1000).toFixed(1)+' 秒'}},200);
async function run(c){const u=ui.get(c);if(!u)return;u.state.textContent='排队中';const p=post('api/run',{cid:c.id,code:c.code});save();await p}
window.google={colab:{kernel:{invokeFunction:async(name,args=[],kwargs={})=>{
    const {id}=await (await post('api/invoke',{cid:active?.id||nb.cells[0].id,name,args,kwargs})).json();
    for(;;){const d=await (await post('api/result',{id})).json();
      if(d.done)return {data:{'application/json':d.v,'text/plain':String(d.v)}};
      await sleep(300)}}},
  output:{setIframeHeight(h,a,o){const u=ui.get(active);if(u&&o?.maxHeight){u.maxH=o.maxHeight;limits(active)}}}}};

// ---- 单元格 ----
function addCell(c,at=nb.cells.length){
  c.id??=uid(); nb.cells.splice(at,0,c);
  const u={}; ui.set(c,u);
  const btn=(t,f)=>el('button',{textContent:t,onclick:f});
  const num=(k,ph)=>{const i=el('input',{type:'number',min:0,placeholder:ph,value:c[k]??''});
    i.onchange=()=>{c[k]=i.value===''?null:+i.value;paint(c);dirty()};return i};
  const move=d=>{const i=nb.cells.indexOf(c), j=i+d; if(j<0||j>=nb.cells.length)return;
    nb.cells.splice(i,1);nb.cells.splice(j,0,c);
    main.insertBefore(u.box,main.children[d>0?j+1:j]||null);u.cm.refresh();dirty()};
  u.code=el('div',{className:'code'}); u.form=el('div',{className:'form'}); u.out=el('div',{className:'out'}); u.state=el('span',{className:'state'});
  u.box=el('div',{className:'cell'},
    el('button',{className:'play',textContent:'▶',title:'运行 (Shift+Enter)，运行中点击停止',onclick:()=>u.box.classList.contains('busy')?post('api/stop'):run(c)}),
    el('div',{className:'body'},
      el('div',{className:'tools'},el('input',{className:'mark',placeholder:'标注（显示在目录）',value:c.title||'',oninput:e=>{c.title=e.target.value;dirty()}}),u.state,'高度',num('h','默认'),'行数',num('n','默认'),
        btn('显示/隐藏代码',()=>{c.hide=u.code.classList.toggle('hide');u.cm.refresh();dirty()}),
        btn('清输出',()=>{u.out.replaceChildren();post('api/clear',{cid:c.id})}),btn('↑',()=>move(-1)),btn('↓',()=>move(1)),
        btn('下方插入',()=>{addCell({code:''},nb.cells.indexOf(c)+1);dirty()}),
        btn('删除',()=>{if(!confirm('删除这个单元格？'))return;
          post('api/clear',{cid:c.id,dead:true});nb.cells.splice(nb.cells.indexOf(c),1);ui.delete(c);u.box.remove();dirty()})),
      el('div',{className:'edit'},u.code,u.form),u.out));
  u.box.addEventListener('click',()=>active=c,true);
  main.insertBefore(u.box,main.children[at]||null);
  u.cm=makeEditor(u.code,c.code,()=>run(c));
  u.cm.on('change',()=>{c.code=u.cm.getValue();buildForm(c);dirty()});
  buildForm(c); limits(c);
  if(u.form.querySelector('label')&&c.code.split('\n').length>30)u.code.classList.add('hide');
  if(c.hide!=null){u.code.classList.toggle('hide',c.hide);u.cm.refresh()}
}
function load(data){
  let cells=data.cells||[];
  cells=cells.map(x=>{
    let code=x.code??x.source??''; if(Array.isArray(code))code=code.join('');
    if(x.cell_type=='markdown')code=code.split('\n').map(l=>'#@markdown '+l).join('\n');
    return {id:x.id,title:x.title,hide:x.hide,code,h:x.h??null,n:x.n??null}});
  nb={cells:[],h:data.h??300,n:data.n??50}; ui.clear(); main.replaceChildren(); for(const k in cursors)delete cursors[k];
  $('#gh').value=nb.h; $('#gn').value=nb.n;
  (cells.length?cells:[{code:''}]).forEach(c=>addCell(c)); toc();
}
$('#add').onclick=()=>{addCell({code:''});dirty()};
$('#all').onclick=async()=>{for(const c of [...nb.cells])await run(c)};
$('#stop').onclick=()=>post('api/stop');
$('#restart').onclick=()=>post('api/restart');
for(const [id,k] of [['#gh','h'],['#gn','n']])$(id).onchange=e=>{nb[k]=Math.max(0,+e.target.value||0);nb.cells.forEach(paint);dirty()};
$('#imp').onchange=async e=>{
  const f=e.target.files[0]; if(!f)return;
  try{const d=JSON.parse(await f.text()); if(!Array.isArray(d.cells))throw Error('缺少 cells 数组');
    if(confirm('覆盖当前笔记本？(旧文件备份为 notebook.json.bak)')){clearTimeout(timer);await save();
      nb.cells.forEach(c=>post('api/clear',{cid:c.id,dead:true}));load(d);clearTimeout(timer);await save('?backup=1')}
  }catch(x){alert('导入失败：'+x.message)}
  e.target.value='';
};
$('#exp').onclick=()=>{const a=el('a',{download:'notebook.json',
  href:URL.createObjectURL(new Blob([JSON.stringify(snapshot(),null,2)],{type:'application/json'}))});a.click()};
// ---- 悬浮窗 ----
const bottom=$('#dock'); let topZ=20;
function makeWin(key,title,w,h){
  let s; try{s=JSON.parse(localStorage[key])}catch{}
  s||={x:30+topZ%5*20,y:70,w,h,open:false};
  const body=el('div',{className:'wbody'}), tab=el('button',{textContent:title}), min=el('button',{textContent:'—',title:'最小化'});
  const bar=el('div',{className:'title'},el('b',{textContent:title}),min), box=el('div',{className:'win'},bar,body);
  Object.assign(box.style,{left:Math.max(0,Math.min(s.x,innerWidth-100))+'px',top:Math.max(0,Math.min(s.y,innerHeight-100))+'px',width:s.w+'px',height:s.h+'px'});
  const keep=()=>{if(box.offsetWidth)Object.assign(s,{x:box.offsetLeft,y:box.offsetTop,w:box.offsetWidth,h:box.offsetHeight});localStorage[key]=JSON.stringify(s)};
  const show=v=>{s.open=v;box.classList.toggle('hide',!v);tab.classList.toggle('on',v);if(v)box.style.zIndex=++topZ;keep()};
  box.addEventListener('pointerdown',()=>box.style.zIndex=++topZ,true);
  bar.onpointerdown=e=>{if(e.target==min)return;const dx=e.clientX-box.offsetLeft, dy=e.clientY-box.offsetTop;
    bar.setPointerCapture(e.pointerId);
    bar.onpointermove=m=>{box.style.left=Math.max(0,Math.min(m.clientX-dx,innerWidth-80))+'px';box.style.top=Math.max(0,Math.min(m.clientY-dy,innerHeight-80))+'px'};
    bar.onpointerup=bar.onpointercancel=()=>{bar.onpointermove=null;keep()}};
  min.onclick=()=>show(false); tab.onclick=()=>show(!s.open);
  document.body.append(box); bottom.append(tab); show(s.open); new ResizeObserver(keep).observe(box);
  return {body,tab,show};
}

// ---- 侧栏：文件管理 / 目录 ----
const side=$('#side'), tocBox=el('div',{className:'list'});
function toc(){
  tocBox.replaceChildren(...nb.cells.filter(c=>c.title?.replace(/^-+/,'').trim()).map(c=>{
    const depth=c.title.match(/^-*/)[0].length, name=c.title.slice(depth).trim();
    const r=el('div',{className:'toc',textContent:name,title:name,onclick:()=>{
      const box=ui.get(c).box; box.style.scrollMarginTop=$('header').offsetHeight+8+'px';
      box.scrollIntoView({behavior:'smooth'}); active=c;
      for(const x of tocBox.children)x.classList.toggle('sel',x==r)}});
    r.style.paddingLeft=12+depth*16+'px'; return r}));
  if(!tocBox.children.length)tocBox.append(el('div',{textContent:'给单元格填写标注后，会显示在这里',className:'bar'}));
}

function filePane(pane){
  let root=localStorage.fmPath||'', parent='', target='', clip=null, seq=0;
  let opened=new Set(); try{opened=new Set(JSON.parse(localStorage.fmOpen))}catch{}
  const picked=new Set();
  const input=el('input'), list=el('div',{className:'list',tabIndex:0}), info=el('div',{className:'bar'});
  const api=async(op,p,extra={})=>(await post('api/fs',{op,path:p,...extra})).json();
  async function go(p=root){
    const mine=++seq, rows=[], d=await api('list',p);
    if(d.error){info.textContent=d.error;if(p){root=localStorage.fmPath='';go()}return}
    if(d.path!=root){picked.clear();target=''}
    root=localStorage.fmPath=d.path; parent=d.parent; input.value=root;
    async function fill(items,depth,dir){
      for(const x of items){
        rows.push(row(x,depth,dir));
        if(x.dir&&opened.has(x.path)){const sub=await api('list',x.path);if(!sub.error)await fill(sub.items,depth+1,x.path)}
      }
    }
    await fill(d.items,0,root);
    if(mine==seq)list.replaceChildren(...rows);
  }
  async function act(op,dst,src){
    if(!src?.length)return info.textContent='请先选择文件';
    info.textContent='处理中…';
    const d=await api(op,dst,{src});
    info.textContent=d.error||(op=='copy'?'已复制到 ':'已移动到 ')+d.path;
    picked.clear(); await go();
  }
  function droppable(node,dst){
    node.ondragover=e=>{e.preventDefault();e.stopPropagation();node.classList.add('over')};
    node.ondragleave=()=>node.classList.remove('over');
    node.ondrop=e=>{e.preventDefault();e.stopPropagation();node.classList.remove('over');
      const t=e.dataTransfer.getData('text');if(t.startsWith('['))act('move',dst(),JSON.parse(t).filter(x=>x!=dst()))};
  }
  function row(x,depth,dir){
    const box=el('input',{type:'checkbox',checked:picked.has(x.path)});
    const icon=x.dir?(opened.has(x.path)?'▾ 📂 ':'▸ 📁 '):'📄 ';
    const r=el('div',{className:'row',draggable:true},box,el('span',{textContent:icon+x.name,title:x.dir?x.name:(x.size/1024).toFixed(1)+' KB'}));
    const mark=()=>{box.checked?picked.add(x.path):picked.delete(x.path);r.classList.toggle('sel',box.checked)};
    r.classList.toggle('sel',box.checked); r.style.paddingLeft=8+depth*16+'px';
    box.onchange=mark;
    r.onclick=e=>{if(e.target==box)return;
      if(!x.dir){box.checked=!box.checked;return mark()}
      target=x.path; opened.has(x.path)?opened.delete(x.path):opened.add(x.path);
      localStorage.fmOpen=JSON.stringify([...opened]); info.textContent='粘贴/新建位置：'+x.name; go()};
    if(x.dir)r.append(el('button',{className:'into',textContent:'进入',onclick:e=>{e.stopPropagation();go(x.path)}}));
    r.ondragstart=e=>e.dataTransfer.setData('text',JSON.stringify(picked.has(x.path)?[...picked]:[x.path]));
    droppable(r,()=>x.dir?x.path:dir);
    return r;
  }
  const btn=(t,f)=>el('button',{textContent:t,onclick:f});
  const hold=op=>{if(!picked.size)return info.textContent='请先选择文件';
    clip={op,src:[...picked]};info.textContent=(op=='copy'?'已复制 ':'已剪切 ')+picked.size+' 项，点目标文件夹后粘贴'};
  const paste=async()=>{if(!clip)return info.textContent='剪贴板是空的';await act(clip.op,target||root,clip.src);if(clip.op=='move')clip=null};
  // 重命名/删除后，同步展开状态、粘贴位置和剪贴板里的路径（nw 为 null 表示已删除）
  const fixPaths=(old,nw,sep)=>{
    const hit=p=>p==old||p.startsWith(old+sep), re=p=>nw?nw+p.slice(old.length):null;
    opened=new Set([...opened].map(p=>hit(p)?re(p):p).filter(Boolean));
    localStorage.fmOpen=JSON.stringify([...opened]);
    if(target&&hit(target))target=re(target)||'';
    if(clip&&clip.src.some(hit))clip=null;
  };
  const rename=async()=>{
    if(picked.size!=1)return info.textContent='重命名请只勾选一项（快捷键 F2）';
    const old=[...picked][0], cur=old.split(/[\\/]/).pop(), name=prompt('新名称',cur);
    if(!name||name==cur)return;
    const d=await api('rename',old,{name});
    if(!d.error)fixPaths(old,d.new,d.sep);
    info.textContent=d.error||'已重命名为 '+name;
    picked.clear(); await go();
  };
  const del=async()=>{
    if(!picked.size)return info.textContent='请先勾选要删除的文件或文件夹（快捷键 Delete）';
    const src=[...picked], names=src.slice(0,8).map(p=>'  '+p.split(/[\\/]/).pop()).join('\n');
    if(!confirm('永久删除以下 '+src.length+' 项？文件夹会连同里面所有内容一起删除，无法恢复。\n\n'+names+(src.length>8?'\n  …还有 '+(src.length-8)+' 项':'')))return;
    info.textContent='删除中…';
    const d=await api('delete',root,{src});
    src.forEach(p=>fixPaths(p,null,d.sep||'/'));
    info.textContent=d.error||'已删除 '+src.length+' 项';
    picked.clear(); await go();
  };
  const up=btn('⬆',()=>go(parent)); droppable(up,()=>parent); droppable(list,()=>root);
  input.onkeydown=e=>{if(e.key=='Enter')go(input.value)};
  list.onclick=e=>{if(e.target==list){target='';info.textContent='粘贴/新建位置：当前目录'}};
  list.onkeydown=e=>{
    if(e.key=='Delete'){e.preventDefault();return del()}
    if(e.key=='F2'){e.preventDefault();return rename()}
    if(!e.ctrlKey&&!e.metaKey)return;
    const f={c:()=>hold('copy'),x:()=>hold('move'),v:paste}[e.key];if(f){e.preventDefault();f()}};
  pane.append(el('div',{className:'bar'},up,input,btn('刷新',()=>go())),
    el('div',{className:'bar'},btn('复制',()=>hold('copy')),btn('剪切',()=>hold('move')),btn('粘贴',paste),btn('重命名',rename),btn('删除',del),
      btn('移动到…',()=>{const t=prompt('目标文件夹',root);if(t)act('move',t,[...picked])}),
      btn('新建文件夹',async()=>{const name=prompt('文件夹名称');if(!name)return;
        const d=await api('mkdir',target||root,{name});info.textContent=d.error||'已创建';
        if(target){opened.add(target);localStorage.fmOpen=JSON.stringify([...opened])}go()})),
    list,info);
  return go;
}

function sidebar(){
  const files=el('div',{className:'pane'}), cells=el('div',{className:'pane'},tocBox);
  const reload=filePane(files);
  const pick=t=>{localStorage.sideTab=t;files.classList.toggle('hide',t!='files');cells.classList.toggle('hide',t!='toc');
    a.classList.toggle('on',t=='files');b.classList.toggle('on',t=='toc');if(t=='files')reload()};
  const a=el('button',{textContent:'📁 文件',onclick:()=>pick('files')}), b=el('button',{textContent:'☰ 目录',onclick:()=>pick('toc')});
  side.append(el('div',{className:'tabs'},a,b),files,cells);
  const show=v=>{localStorage.side=v?'1':'0';side.classList.toggle('hide',!v);document.body.classList.toggle('sided',v)};
  $('#tg').onclick=()=>show(side.classList.contains('hide'));
  side.style.width=(localStorage.sideW||280)+'px';
  new ResizeObserver(()=>{const w=side.offsetWidth;if(w){localStorage.sideW=w;document.body.style.setProperty('--side',w+'px')}}).observe(side);
  new ResizeObserver(()=>document.body.style.setProperty('--top',$('header').offsetHeight+'px')).observe($('header'));
  show(localStorage.side?localStorage.side=='1':innerWidth>700);
  pick(localStorage.sideTab||'files');
}

// ---- 终端 ----
let tq=Promise.resolve();
const terms=[], newBtn=el('button',{textContent:'＋ 终端'});
function addTerm(i){
  const win=makeWin('term'+i,'终端 '+(i+1),640,360), host=el('div',{className:'term'});
  const xt=new Terminal({fontSize:13}), fit=new FitAddon.FitAddon(); xt.loadAddon(fit);
  let opened=false;
  const send=d=>{tq=tq.then(()=>post('api/term/write',{i,...d})).catch(()=>{})};
  xt.onData(data=>send({data})); xt.onResize(({rows,cols})=>send({rows,cols}));
  win.body.append(host);
  new ResizeObserver(()=>{if(!host.offsetWidth)return;if(!opened){xt.open(host);opened=true}fit.fit()}).observe(host);
  terms[i]={xt,win}; newBtn.classList.toggle('hide',terms.length>=3);
}
newBtn.onclick=async()=>{
  const d=await (await post('api/term/new')).json(); if(d.error)return alert(d.error);
  for(let i=0;i<d.n;i++)if(!terms[i])addTerm(i);
  terms[d.n-1].win.show(true); wake();
};
async function termLoop(){
  const pos=[];
  for(;;){
    try{
      const d=await (await post('api/term/read',{pos})).json();
      d.terms.forEach((t,i)=>{if(!terms[i])addTerm(i);terms[i].xt.write(t.data);pos[i]=t.end});
    }catch(x){await sleep(1000)}
  }
}

{
  const text=el('pre'), panel=el('div',{id:'logbox',className:'hide'},el('button',{textContent:'停止当前任务',onclick:()=>post('api/stop')}),text);
  document.body.append(panel,el('button',{id:'logbtn',textContent:'📋 log',onclick:()=>panel.classList.toggle('hide')}));
  (async()=>{for(;;){
    if(!panel.classList.contains('hide'))try{const t=performance.now(), r=await (await post('api/log')).json();text.textContent='请求往返 '+Math.round(performance.now()-t)+' 毫秒\n'+r.text}catch(x){text.textContent='连不上服务：'+x}
    await sleep(1000)}})();
}
history.scrollRestoration='manual';
addEventListener('pagehide',()=>sessionStorage.y=scrollY);
sidebar(); bottom.append(newBtn);
fetch('api/notebook').then(r=>r.json()).then(d=>{
  load(d);
  if(!d.cells?.length||d.cells.some(c=>!c.id))save();
  syncLoop();
});
</script>"""

if __name__ == "__main__":
    atexit.register(kill)
    threading.Thread(target=guarded, daemon=True).start()
    threading.Thread(target=kernel, daemon=True).start()  # 启动时就预热内核，第一次点运行不用再等进程启动
    import logging
    logging.getLogger("werkzeug").setLevel(logging.ERROR)  # 不逐条打印请求
    print("打开 http://127.0.0.1:5000")
    app.run("127.0.0.1", 5000, threaded=True)
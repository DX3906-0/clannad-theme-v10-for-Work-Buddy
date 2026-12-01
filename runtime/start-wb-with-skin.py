#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBuddy 启动并注入 Clannad 主题（带日志 + 端口自动重读）"""
import os
import sys
import time
import json
import socket
import urllib.request
from urllib.parse import urlsplit

# ---------------------------------------------------------------- 路径配置
# 全部自动探测，无需改代码即可在其他机器上跑。任一变量都可用环境变量覆盖：
#   WBX_ROOT        WorkBuddy 用户数据目录（默认为 ~/.workbuddy）
#   WBX_THEME       主题脚本路径（默认 WBX_ROOT/skills/clannad-theme-v10/clannad-theme-console.js）
#   WBX_WB_EXE      WorkBuddy 主程序路径（默认自动在 LOCALAPPDATA 下查找）
#   WBX_PYTHON      pythonw/python 解释器（默认当前解释器）
ROOT = os.environ.get('WBX_ROOT') or os.path.join(os.path.expanduser('~'), '.workbuddy')


def _find_python():
    """优先环境变量，其次 WorkBuddy 自带的 python，最后回落当前解释器。"""
    if os.environ.get('WBX_PYTHON'):
        return os.environ['WBX_PYTHON']
    base = os.path.join(ROOT, 'binaries', 'python', 'versions')
    if os.path.isdir(base):
        for ver in sorted(os.listdir(base), reverse=True):
            for exe in ('pythonw.exe', 'python.exe'):
                p = os.path.join(base, ver, exe)
                if os.path.exists(p):
                    return p
    return sys.executable


def _find_wb_exe():
    """在常见安装位置查找 WorkBuddy.exe。"""
    if os.environ.get('WBX_WB_EXE'):
        return os.environ['WBX_WB_EXE']
    local = os.environ.get('LOCALAPPDATA', '')
    for cand in (
        os.path.join(local, 'Programs', 'WorkBuddy', 'WorkBuddy.exe'),
        r'C:\Program Files\WorkBuddy\WorkBuddy.exe',
        r'C:\Program Files (x86)\WorkBuddy\WorkBuddy.exe',
    ):
        if cand and os.path.exists(cand):
            return cand
    return os.path.join(local, 'Programs', 'WorkBuddy', 'WorkBuddy.exe')


PYTHON = _find_python()
CDP_SCRIPT = os.path.join(ROOT, 'wb-cdp.py')
THEME_FILE = os.environ.get('WBX_THEME') or os.path.join(
    ROOT, 'skills', 'clannad-theme-v10', 'clannad-theme-console.js')
PORT_FILE = os.path.join(ROOT, 'app', 'session', 'DevToolsActivePort')
WB_EXE = _find_wb_exe()
LOG_FILE = os.path.join(ROOT, 'scripts', 'inject.log')

# 把 print 重定向到日志文件：pythonw 运行环境无控制台，直接 print 会抛
# AttributeError('NoneType' has no attribute 'write') 导致脚本崩溃。
try:
    _logf = open(LOG_FILE, 'a', encoding='utf-8')
    sys.stdout = _logf
    sys.stderr = _logf
except Exception:
    pass


def log(msg):
    ts = time.strftime('%Y-%m-%d %H:%M:%S')
    line = f'[{ts}] {msg}'
    try:
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def get_cdp_port():
    """从 DevToolsActivePort 文件读取 CDP 端口（每次重新读，避免读到残留旧端口）"""
    try:
        if not os.path.exists(PORT_FILE):
            return None
        with open(PORT_FILE, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if line.isdigit():
                    return int(line)
    except Exception as e:
        log(f'读取端口文件失败: {e}')
    return None


def check_wb_running(port):
    """检查指定端口的 CDP 是否有 WorkBuddy 页面"""
    if not port:
        return False
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/json', timeout=1) as r:
            targets = json.load(r)
            for t in targets:
                if t.get('type') == 'page' and 'WorkBuddy' in t.get('title', ''):
                    return True
    except Exception:
        pass
    return False


def wait_for_wb(timeout=45):
    """等待 WorkBuddy 启动：每轮重新读取端口文件并用新端口探测"""
    log('等待 WorkBuddy CDP 就绪(每轮重读端口)...')
    for i in range(timeout):
        port = get_cdp_port()
        if port and check_wb_running(port):
            log(f'CDP 就绪，端口={port}（第 {i+1}s）')
            return port
        time.sleep(1)
    return None


def read_host_state(wb_cdp, t):
    """读主窗口当前主题 key 与激活状态，供内嵌 iframe 跟随（保持观感一致）"""
    try:
        ws, _ = wb_cdp.connect(t['id'])
        try:
            v = wb_cdp.evaluate(ws, """
(function(){
    var k = 'fuko';
    try { var st = JSON.parse(localStorage.getItem('wbx-theme-state') || '{}'); if (st.theme) k = st.theme; } catch(e) {}
    return JSON.stringify({ theme: k, active: document.body.classList.contains('wbx-active') });
})()""")
            d = json.loads(v) if isinstance(v, str) else {}
            return d.get('theme', 'fuko'), bool(d.get('active'))
        finally:
            ws.close()
    except Exception as e:
        log(f'读取主窗口主题状态失败: {e}')
    return 'fuko', True


def read_user_intent(wb_cdp, t):
    """读主窗 localStorage 的用户意愿（不依赖 body class——还原后 class 已被移除）。
    active 显式 False = 用户点过「还原默认」→ 守护 sweep 不得再注入
    （9/21「还原后被守护 20s 内注回」根因：旧版 sweep 无条件注入 + 注入前把 active 强制改回 true）。
    返回 (theme_key, active)；active 为 None（从未写入）时视作 True。"""
    try:
        ws, _ = wb_cdp.connect(t['id'])
        try:
            v = wb_cdp.evaluate(ws, """
(function(){
    var d = { theme: null, active: null };
    try {
        var st = JSON.parse(localStorage.getItem('wbx-theme-state') || '{}');
        if (st.theme) d.theme = st.theme;
        if (typeof st.active === 'boolean') d.active = st.active;
    } catch(e) {}
    return JSON.stringify(d);
})()""")
            d = json.loads(v) if isinstance(v, str) else {}
        finally:
            ws.close()
        return (d.get('theme') or 'fuko'), d.get('active')
    except Exception as e:
        log(f'读取用户意愿失败: {e}')
    return 'fuko', True


def load_wb_cdp(port):
    os.environ['CDP_PORT'] = str(port)
    sys.path.insert(0, ROOT)
    import importlib.util
    spec = importlib.util.spec_from_file_location('wb_cdp', CDP_SCRIPT)
    wb_cdp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wb_cdp)

    # ⚠️ wb-cdp.py 的 connect() 在 target 已销毁时 raise 的是 SystemExit（不是 Exception）。
    # 本文件所有保护都是 except Exception，接不住它 → 穿透 inject_target / sweep / 守护循环 /
    # main，进程无任何日志直接退出。触发场景：用户关窗口的瞬间守护正在巡检，list_targets
    # 刚列出该 target，下一步 connect 时它已消失（11-26、11-28 两次守护死亡的共同特征）。
    # 守护一死，之后渲染进程一重载皮肤就没人补注 → 「时间一长皮肤自己消失」。
    # 这里统一把 SystemExit 转成普通异常，让各调用点现有的 except 自然接住。
    _raw_connect = wb_cdp.connect

    def _safe_connect(target_id):
        try:
            return _raw_connect(target_id)
        except SystemExit as e:
            raise RuntimeError(str(e) or 'target not found') from None

    wb_cdp.connect = _safe_connect
    return wb_cdp


def is_loopback_http_url(url):
    """本机预览服务 URL（PDF/Markdown/产物预览），不能当成 WorkBuddy 页面注入主题。"""
    u = (url or '').strip()
    if not (u.lower().startswith('http://') or u.lower().startswith('https://')):
        return False
    try:
        host = (urlsplit(u).hostname or '').lower().rstrip('.')
    except Exception:
        return False
    return host in ('127.0.0.1', 'localhost', '::1', '0.0.0.0') or host.endswith('.localhost')


def is_remote_page(url):
    """真正的远程网页 iframe（资料库/专家/技能/连接器/自动化/更多，均为 workbuddy.cn）。
    内联文档（about:srcdoc / about:blank / blob: / data:）是智能体 widget（流程图/图表）的
    内容容器，绝不能注入：铺上 #wbx-glass 壁纸后卡片内部会被壁纸盖住，用户看到的就是
    「AI 输出的流程图被渲染成壁纸」（9/17 根因：此前把「所有 iframe」都当成远程网页）。
    ⚠️ 11/29：loopback（127.0.0.1/localhost）的 http iframe 不是远程网页，是应用内置的本地
    文档预览（markdown-shared-guest / miora-viewer 等）。此前只看协议就把它们当远程页 →
    主题脚本在 loopback 里按守卫「清理后早退」并把 __WBX_INJECTED__ 置空 → 守护每轮都判定
    「尚未注入」→ 每 20 秒重传一遍 4MB 主题脚本（日志里 miora-viewer 一次会话重复注入数十次）。
    主题脚本自身 11/3 已有同款 loopback 守卫，这里对齐。"""
    u = (url or '').strip()
    low = u.lower()
    if not (low.startswith('http://') or low.startswith('https://')):
        return False
    try:
        host = (urlsplit(u).hostname or '').lower().rstrip('.')   # 去尾点：'localhost.' 与 'localhost' 等效
    except Exception:
        return False
    if host in ('127.0.0.1', 'localhost', '::1', '0.0.0.0') or host.endswith('.localhost'):
        return False
    return True


def purge_inline_iframe(wb_cdp, t, tag, url):
    """内联 iframe：只清理，绝不注入。若历史注入残留（__WBX_EMBED__ / #wbx-glass /
    body.wbx-active），就地跑一遍主题脚本的清理段把它还原——关掉嵌入标志后再执行，
    脚本开头会移除自己写的 style/DOM 层，随后命中环境守卫直接退出。"""
    title = (t.get('title') or '')[:30]
    try:
        ws, target = wb_cdp.connect(t['id'])
    except Exception:
        return 'skip'
    try:
        ws.call('Runtime.enable')
        poisoned = wb_cdp.evaluate(ws, """
(function(){
    return !!(window.__WBX_EMBED__ || window.__WBX_INJECTED__ ||
        document.getElementById('wbx-glass') ||
        (document.body && document.body.classList.contains('wbx-active')));
})()""")
        if str(poisoned).strip().lower() not in ('true', '1'):
            return 'skip'
        with open(THEME_FILE, 'r', encoding='utf-8') as f:
            code = f.read()
        r = wb_cdp.evaluate(ws, '(function(){window.__WBX_EMBED__=false;window.__WBX_INJECTED__=undefined;'
                                'try{\n' + code + '\n}catch(e){} return "purged";})()')
        log(f'[inline-iframe][{title}] 误注入已清理: {r} url={url[:50]}')
        return 'purged'
    except Exception as e:
        log(f'[inline-iframe][{title}] 清理异常: {e}')
        return 'fail'
    finally:
        try:
            ws.close()
        except Exception:
            pass


_LOCAL_PREVIEW_RELOAD_AT = {}


def purge_loopback_page(wb_cdp, t, url):
    """loopback 顶层页是本地 PDF/文档预览，不是 WorkBuddy UI，绝不注入主题。
    旧版守护曾把 http://127.0.0.1:39099/static/pdf/pc.html 当普通 page 注入，
    主题的通用 [class*=overlay] 规则命中 PDF 的 .overlay-canvas → blur(14px)，
    导致右侧 PDF 产物整页发糊。
    若页面已有主题残留，reload 一次恢复其原始文档 CSS；对同 URL 设置冷却，避免重复刷新。
    """
    title = (t.get('title') or '')[:50]
    url_key = (url or '').split('?', 1)[0]
    try:
        ws, _ = wb_cdp.connect(t['id'])
    except Exception as e:
        log(f'[local-preview][{title}] 连接失败，跳过注入: {e}')
        return 'skip'
    try:
        poisoned = wb_cdp.evaluate(ws, """(function(){
          return !!(window.__WBX_INJECTED__ || document.body.classList.contains('wbx-active') ||
                    document.querySelector('style[data-wbx="theme"]') || document.getElementById('wbx-glass'));
        })()""")
        if str(poisoned).strip().lower() not in ('true', '1'):
            return 'skip'
        now = time.monotonic()
        last = _LOCAL_PREVIEW_RELOAD_AT.get(url_key, 0)
        if now - last < 15:
            return 'skip'
        _LOCAL_PREVIEW_RELOAD_AT[url_key] = now
        ws.call('Page.reload', {'ignoreCache': False})
        log(f'[local-preview][{title}] 检测到主题残留，已刷新恢复原生预览；后续不再注入 url={url_key[:100]}')
        return 'purged'
    except Exception as e:
        log(f'[local-preview][{title}] 清理异常，停止注入: {e}')
        return 'fail'
    finally:
        try:
            ws.close()
        except Exception:
            pass


def inject_target(wb_cdp, t, tag, theme_key='fuko', host_active=True):
    title = (t.get('title') or '')[:30]
    url = (t.get('url') or '')
    is_iframe = t.get('type') == 'iframe'
    # loopback 顶层 page（尤其本机 PDF viewer）也是原生预览，不可按普通页面注入；
    # 旧主题会把 PDF 的 overlay-canvas 误当弹层磨砂，直接将整份 PDF 模糊。
    if not is_iframe and t.get('type') == 'page' and is_loopback_http_url(url):
        return purge_loopback_page(wb_cdp, t, url)
    # ⚠️ 只有 http(s) 远程页才算「嵌入页」；about:srcdoc 等内联 iframe 是智能体 widget 的内容
    # 容器，一律只清理不注入（9/17「流程图被渲染成壁纸」根因）。
    if is_iframe and not is_remote_page(url):
        return purge_inline_iframe(wb_cdp, t, tag, url)
    embed = is_iframe
    try:
        ws, target = wb_cdp.connect(t['id'])
    except Exception as e:
        log(f'[{"iframe" if embed else "page"}][{title}] 连接失败: {e}')
        return 'fail'
    try:
        ws.call('Runtime.enable')
        # 9/29:设置界面已改为独立窗口(page target,DOM 特征 .settings-window-root)，
        # 它保持原生外观——立绘/粒子图层会铺满其透明壳，绝不注入
        if not embed:
            try:
                if str(wb_cdp.evaluate(
                        ws, "!!document.querySelector('.settings-window-root, .settings-modal--window')")
                       ).strip().lower() in ('true', '1'):
                    log(f'[page][{title}] 设置窗口，跳过注入')
                    return 'skip'
            except Exception:
                pass
        # 幂等：已注入且玻璃层仍在则跳过（页面导航后 glass 会消失，需重注）
        already = wb_cdp.evaluate(
            ws, f'!!(window.__WBX_INJECTED__ === {json.dumps(tag)} && document.getElementById("wbx-glass"))')
        if already:
            return 'skip'

        if embed:
            if not host_active:
                # 主窗口已还原默认主题 → iframe 同步还原，避免主窗无皮肤而内嵌页还有皮肤
                r = wb_cdp.evaluate(ws, "(function(){"
                                        "if(window.__WBX_RESTORED__) return 'skip';"
                                        "if(window.__wbxRestore){window.__wbxRestore();}"
                                        "window.__WBX_RESTORED__ = true; return 'restored';})()")
                log(f'[iframe][{title}] 主窗已还原，同步还原: {r}')
                return 'skip'
            # 远程网页 iframe（workbuddy.cn）：主文档 CSS 无法穿透，必须单独注入。
            # 置位嵌入标志（跳过切换器/粒子）并传入主窗口当前主题 key，保持一致观感
            wb_cdp.evaluate(
                ws, 'window.__WBX_EMBED__ = true; window.__WBX_RESTORED__ = false;'
                    ' window.__WBX_EMBED_THEME__ = %s;' % json.dumps(theme_key))

        with open(THEME_FILE, 'r', encoding='utf-8') as f:
            code = f.read()

        pre = 'window.__WBX_EMBED__ = true;' if embed else ''
        wrapped = ('(function(){' + pre + 'try{\n' + code +
                   '\n;window.__WBX_INJECTED__=' + json.dumps(tag) +
                   ';return "OK_INJECTED";}catch(e){return "THROW: "+(e && e.message ? e.message : String(e))}})()')
        result = wb_cdp.evaluate(ws, wrapped)
        log(f'[{"iframe" if embed else "page"}][{title}] 注入={result} url={url[:70]}')
        if isinstance(result, str) and result.startswith('OK'):
            return 'ok'
        return 'fail'
    except Exception as e:
        log(f'[{"iframe" if embed else "page"}][{title}] 注入异常: {e}')
        return 'fail'
    finally:
        try:
            ws.close()
        except Exception:
            pass


def inject_theme(port, watch_seconds=0):
    """注入主题到主窗口 + 所有远程网页 iframe，并守护扫描新出现的 target。
    资料库/专家/技能/连接器/自动化/更多等页面都是懒创建的 iframe：用户点到才创建，
    单次注入必然漏掉，必须长时守护补注；否则这些页面永远是原生白底。
    守护空闲后自动降频（20s 一次轻量 HTTP 探测），开销可忽略。
    默认 watch_seconds=0 表示永久守护：此前默认 10800s(3h) 到期后脚本直接退出、
    不自重启，应用随后重启就没人注入 → 皮肤消失（11-20/11-22 两次）。
    仅在显式设置 WB_GUARD_SECONDS>0 时才启用超时（调试/一次性场景）。"""
    log(f'开始注入，端口={port}')
    try:
        wb_cdp = load_wb_cdp(port)
        tag = str(int(os.path.getmtime(THEME_FILE)))
        log(f'主题版本标记: {tag}')

        ok_count = 0

        # 双击快捷方式 / 守护重启 = 明确想启用皮肤：重置「还原」标记（active→true）。
        # ⚠️ 仅本进程启动这一次；之后 sweep 只读不写——用户中途点「还原默认」后，
        # 本守护不会再把皮肤注回去（9/21 修复）。
        def activate_intent():
            try:
                for t in wb_cdp.list_targets():
                    if t.get('type') != 'page':
                        continue
                    try:
                        ws, _ = wb_cdp.connect(t['id'])
                        wb_cdp.evaluate(ws, """
(function(){
    try {
        var st = JSON.parse(localStorage.getItem('wbx-theme-state') || '{}');
        st.active = true;
        localStorage.setItem('wbx-theme-state', JSON.stringify(st));
    } catch(e) {}
    return 'ok';
})()""")
                        ws.close()
                    except Exception:
                        pass
            except Exception as e:
                log(f'重置激活意愿失败: {e}')

        def sweep():
            nonlocal ok_count
            try:
                ts = wb_cdp.list_targets()
            except Exception as e:
                log(f'扫描 target 失败: {e}')
                return False
            injected_any = False
            # 顺序要紧：先注入主窗口并读出其主题状态，再据此注入内嵌 iframe
            theme_key, host_active = 'fuko', True
            for t in ts:
                if t.get('type') != 'page':
                    continue
                # ⚠️ 先读用户意愿：显式 active=false = 用户点过「还原默认」→ 主窗不再注入，
                # iframe 走下方同步还原分支（9/21「还原后被守护 20s 内注回」修复）。
                # 想再启用：点切换器选主题，或双击桌面快捷方式（启动时重置激活意愿）。
                k, active = read_user_intent(wb_cdp, t)
                if active is False:
                    theme_key, host_active = k, False
                    continue
                if inject_target(wb_cdp, t, tag, theme_key, True) == 'ok':
                    ok_count += 1
                    injected_any = True
                theme_key, host_active = read_host_state(wb_cdp, t)
            for t in ts:
                if t.get('type') != 'iframe':
                    continue
                if inject_target(wb_cdp, t, tag, theme_key, host_active) == 'ok':
                    ok_count += 1
                    injected_any = True
            return injected_any

        # 启动期的首次注入出错也不退出进程：照样进入守护循环，后续轮次自动补注
        # （此前任一异常都会让外层 return False → 进程退出 → 皮肤此后无人注入）
        for _init in (activate_intent, sweep):
            try:
                _init()
            except BaseException as e:
                log(f'启动期注入异常(已忽略，交给守护循环重试): {type(e).__name__}: {str(e)[:200]}')

        if watch_seconds > 0:
            log(f'进入守护扫描（最长 {watch_seconds}s，空闲后降频至 20s）...')
            deadline = time.time() + watch_seconds
        else:
            log('进入守护扫描（永久守护，空闲后降频至 20s）...')
            deadline = None
        fast_until = time.time() + 90      # 启动后 90s 内高频扫描，覆盖连续切页操作
        # 探测连续失败计数：单次失败不再判定「已退出」。本机出现过动态端口耗尽(WinError 10048)、
        # 系统繁忙导致 1s 超时等瞬时失败，旧逻辑一次失败就永久退出守护，属于误杀。
        miss_limit = 5
        misses = 0
        while deadline is None or time.time() < deadline:
            time.sleep(4 if time.time() < fast_until else 20)
            try:
                if check_wb_running(get_cdp_port()):
                    misses = 0
                else:
                    misses += 1
                    if misses >= miss_limit:
                        log(f'WorkBuddy 已退出（连续 {misses} 次探测无响应），守护结束')
                        break
            except BaseException as e:
                log(f'探测 WorkBuddy 状态异常: {type(e).__name__}: {e}')
            try:
                if sweep():
                    fast_until = time.time() + 90   # 有新页面注入成功，回到高频档
            # BaseException：守护是永久进程，任何单轮错误都只记录、不退出
            # （此前 except Exception 接不住 SystemExit，一次 target 竞态就杀死整个守护）
            except BaseException as e:
                log(f'守护扫描异常(已忽略，继续守护): {type(e).__name__}: {str(e)[:200]}')
        log(f'守护结束，累计成功注入 {ok_count} 次')
        return ok_count > 0
    except BaseException as e:
        log(f'注入异常: {type(e).__name__}: {e}')
        import traceback
        traceback.print_exc()
    return False


# 单实例锁：桌面快捷方式被多次点击时，不允许多个常驻守护同时注入、互相清理 DOM。
# 多个守护会交错执行「清样式/重建玻璃层」，表现为模糊层持续闪烁（12/1 实测 4 个实例）。
# 独占本机回环端口，随进程退出自动释放；与 skin-watchdog 使用的 47311 不冲突。
_SINGLETON_SOCKET = None
_SINGLETON_PORT = 47312


def acquire_singleton():
    global _SINGLETON_SOCKET
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(('127.0.0.1', _SINGLETON_PORT))
        sock.listen(1)
    except OSError as e:
        try:
            sock.close()
        except Exception:
            pass
        log(f'已有主题注入守护运行（端口 {_SINGLETON_PORT} 被占用），本实例退出: {e}')
        return False
    _SINGLETON_SOCKET = sock
    return True


def main():
    if not acquire_singleton():
        return 0
    log('=' * 40)
    log('WorkBuddy 启动并注入 Clannad 主题')
    log('=' * 40)

    port = get_cdp_port()
    log(f'初始端口: {port}')

    if port and check_wb_running(port):
        log('WorkBuddy 已在运行，直接注入')
    else:
        log('WorkBuddy 未运行，启动中...')
        try:
            os.startfile(WB_EXE)
        except Exception as e:
            log(f'启动 WorkBuddy 失败: {e}')
            return 1
        port = wait_for_wb()
        if not port:
            log('错误: 等待 WorkBuddy 启动超时（端口可能已变更）')
            return 1
        log(f'WorkBuddy 已启动，端口={port}')

    watch = int(os.environ.get('WB_GUARD_SECONDS', '0'))
    ok = inject_theme(port, watch)
    if ok:
        log('✅ 主题已注入! 请查看 WorkBuddy 是否显示皮肤（必要时刷新页面）')
    else:
        log('❌ 主题注入失败，请检查 inject.log 与上方面板输出')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as e:
        log(f'未捕获异常: {e}')
        sys.exit(1)

import time, random, yaml, requests, logging, re, os, signal, threading, subprocess
from datetime import datetime
from collections import Counter
from urllib.parse import urlparse, parse_qs
from fake_useragent import UserAgent
from concurrent.futures import ThreadPoolExecutor
from DrissionPage import Chromium, ChromiumOptions

try:
    import msvcrt  # Windows: 用于无回车按键检测（按 q 退出）
except Exception:
    msvcrt = None

# 配置日志记录
LOG_DIR = 'logs'
os.makedirs(LOG_DIR, exist_ok=True)
log_date = datetime.now().strftime('%Y%m%d')
log_file = os.path.join(LOG_DIR, f'contactPutianHospital_{log_date}.log')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    datefmt='%y-%m-%d %H:%M:%S',
    handlers=[logging.FileHandler(log_file, encoding='utf-8'), logging.StreamHandler()]
)
logger = logging.getLogger(__name__)

# 全局停止标记：用于 Ctrl+C / 自定义按键退出
STOP_EVENT = threading.Event()

def _handle_sigint(sig, frame):
    """在 Windows/VSCode 终端中接收 Ctrl+C（SIGINT）。

    说明：
    - 仅设置 STOP_EVENT 往往无法打断 requests/浏览器等阻塞调用，表现为“怎么按都停不掉”。
    - 这里显式抛出 KeyboardInterrupt，让主线程尽快中断。
    """
    STOP_EVENT.set()
    raise KeyboardInterrupt

try:
    signal.signal(signal.SIGINT, _handle_sigint)
except Exception:
    # 某些运行环境可能不允许注册信号处理器
    pass

# 读取配置文件
with open('config.yaml', 'r', encoding='utf-8') as config_file:
    config = yaml.safe_load(config_file)

# 浏览器启动配置
chrome_config = config.get('browser', {}).get('chrome_options', {})
USER_DATA_DIR = str(chrome_config.get('user_data_dir') or '').strip()
USER_DATA_DIR = os.path.normpath(os.path.abspath(os.path.expandvars(os.path.expanduser(USER_DATA_DIR)))) if USER_DATA_DIR else ''
PROFILE_DIRECTORY = str(chrome_config.get('profile_directory') or '').strip()

# auto_port() 会自动分配端口和独立用户目录，与显式 set_user_data_path() 的目标冲突。配置了用户目录时必须关闭 auto_port。
use_auto_port = bool(chrome_config.get('auto_port', False)) and not bool(USER_DATA_DIR)
co = (ChromiumOptions(read_file=False)
.no_imgs(chrome_config.get('no_imgs', False))
.headless(chrome_config.get('headless', False))
.auto_port(use_auto_port)
.set_user_agent(UserAgent().random)
.set_browser_path(chrome_config.get('browser_path', '')))

if USER_DATA_DIR:
    if '<' in USER_DATA_DIR or '>' in USER_DATA_DIR or '%' in USER_DATA_DIR:
        raise ValueError(
            'browser.chrome_options.user_data_dir 尚未正确配置：请填写实际用户数据目录，'
            '或使用可展开的环境变量路径。'
        )
    co.set_user_data_path(USER_DATA_DIR)
    logger.info('备用浏览器将使用用户数据目录：%s', USER_DATA_DIR)

if PROFILE_DIRECTORY:
    co.set_argument(f'--profile-directory={PROFILE_DIRECTORY}')

BAIDU_URL = config['browser']['baidu_url']
TEL_NUMBER = config['browser']['tel_number']  # 手机号码
TEL_NAME = config['browser']['tel_name']  # 名字(可选)
ENABLE_OTP = config['browser']['enable_otp']  # 是否启用验证码功能

titles = config['interaction_templates']['titles'] # 定义医生和护士的称谓
relatives = config['interaction_templates']['relatives'] # 定义亲属的称谓
situations = config['interaction_templates']['situations'] # 定义更丰富的不同情况描述
contact_methods = config['interaction_templates']['contact_methods'] # 更丰富的联系方式描述
greetings = config['interaction_templates']['greetings'] # 更丰富的打招呼方式

DEDUP_CONFIG = config.get('deduplication', {})
ENABLE_LINK_DEDUP = DEDUP_CONFIG.get('enable_link_dedup', True)
ENABLE_INSTITUTION_DEDUP = DEDUP_CONFIG.get('enable_institution_dedup', False)
ENABLE_TITLE_DEDUP = DEDUP_CONFIG.get('enable_title_dedup', True)
SHOW_DUPLICATE_EXAMPLES = max(0, int(DEDUP_CONFIG.get('show_duplicate_examples', 3)))
DEBUG_MODE = bool(config.get('dialogue_mode',{}).get('ai_config',{}).get('debug_mode',True))

def extract_institution_key(url: str) -> str:
    """
    提取机构去重键，优先使用 imid，其次使用 ada 机构短码（/site/<org>/）
    """
    clean_url = (url or '').strip()
    if not clean_url:
        return ''

    # 1. 优先尝试提取 imid
    try:
        parsed = urlparse(clean_url)
        qs = parse_qs(parsed.query)
        imid_list = qs.get('imid')
        if imid_list and imid_list[0]:
            return f"imid:{imid_list[0]}"
    except Exception:
        pass

    # 2. 其次尝试提取 ada 站点 ID
    match = re.search(r'ada\.baidu\.com/site/([^/\s]+)/', clean_url, re.IGNORECASE)
    if match:
        return f"ada_site:{match.group(1).lower()}"

    # 3. 最后降级到用域名/路径
    parsed = urlparse(clean_url)
    host = (parsed.netloc or '').lower()
    first_segment = ''
    if parsed.path:
        parts = [p for p in parsed.path.strip('/').split('/') if p]
        if parts:
            first_segment = parts[0].lower()

    return f"{host}/{first_segment}" if first_segment else host

def prepare_target_urls(raw_urls):
    """
    清洗并去重 URL，输出用户友好的去重统计日志
    """
    cleaned_urls = [line.strip() for line in raw_urls if line and line.strip()]
    total_raw_count = len(cleaned_urls)

    duplicate_link_count = 0
    duplicate_institution_count = 0
    duplicate_examples = []

    urls_after_link_dedup = []
    seen_links = set()

    if ENABLE_LINK_DEDUP:
        for url in cleaned_urls:
            if url in seen_links:
                duplicate_link_count += 1
                if len(duplicate_examples) < SHOW_DUPLICATE_EXAMPLES:
                    duplicate_examples.append(f"[重复链接] {url}")
                continue
            seen_links.add(url)
            urls_after_link_dedup.append(url)
    else:
        urls_after_link_dedup = cleaned_urls

    final_urls = []
    if ENABLE_INSTITUTION_DEDUP:
        seen_institutions = {}
        for url in urls_after_link_dedup:
            institution_key = extract_institution_key(url)
            key = institution_key or url
            if key in seen_institutions:
                duplicate_institution_count += 1
                if len(duplicate_examples) < SHOW_DUPLICATE_EXAMPLES:
                    duplicate_examples.append(
                        f"[重复机构] {key} | 保留: {seen_institutions[key]} | 跳过: {url}"
                    )
                continue
            seen_institutions[key] = url
            final_urls.append(url)
    else:
        final_urls = urls_after_link_dedup

    logger.info(
        "链接预处理完成：原始 %s 条，去重后 %s 条（重复链接 %s 条，重复机构 %s 条）",
        total_raw_count,
        len(final_urls),
        duplicate_link_count,
        duplicate_institution_count,
    )

    for example in duplicate_examples:
        logger.info("去重示例：%s", example)

    return final_urls

def is_ai_refusal_response(message):
    """识别模型拒绝/安全说明，避免把拒绝文本当作用户消息。"""
    text = (message or '').strip()
    if not text:
        return False
    patterns = (
        r'^(?:抱歉[，,。！! ]*)?(?:我)?(?:不能|无法|不可以|拒绝)(?:直接)?(?:帮|协助|生成|提供|满足|执行)',
        r'^(?:I\s+)?(?:cannot|can\'t|won\'t)\s+(?:help|assist|generate|provide)',
        r'^作为(?:一个)?AI(?:助手)?[，,:：]',
    )
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)


def generate_ai_message(config, full_context):
    """
    使用自定义 AI API 生成对话消息
    :param config: 配置字典
    :param context: 标题和上下文的字典
    :return: 生成的对话消息字符串
    """
    try:
        if STOP_EVENT.is_set():
            return None

        hospital_name = full_context.get('title', '')
        context_str = full_context.get('context', '')

        # 准备 API 请求参数
        ai_config = config['dialogue_mode']['ai_config']
        content = ai_config['prompt_template'].format(
            tel_number=TEL_NUMBER,
            tel_name=TEL_NAME,
            hospital_name=hospital_name,
            chat_context=context_str
        )
        payload = {
            "model": ai_config['model'],
            "messages": [{"role": "user", "content": content}],
            **ai_config['request_params']
        }

        # 发送 API 请求（增加连接与读取超时，避免长时间阻塞）
        response = requests.post(
            f"{ai_config['base_url']}/chat/completions",
            headers={
                "Authorization": f"Bearer {ai_config['api_key']}",
                "Content-Type": "application/json"
            },
            json=payload,
            proxies={"http": "", "https": ""},
            # Ctrl+C 更容易生效；同时避免网络卡住时看起来“无法终止”
            timeout=(5, 45)
        )
        response.raise_for_status()

        # 解析响应并做完整性校验
        result = response.json()
        choices = result.get('choices') or []
        if not choices:
            raise ValueError(f"AI 响应缺少 choices: {result}")

        choice = choices[0] or {}
        message = choice.get('message') or {}
        raw_content = message.get('content', '')
        finish_reason = choice.get('finish_reason')

        if isinstance(raw_content, list):
            generated_message = ''.join(
                part.get('text', '') if isinstance(part, dict) else str(part)
                for part in raw_content
            ).strip()
        else:
            generated_message = str(raw_content).strip()

        if not generated_message:
            raise ValueError(f"AI 响应 content 为空，finish_reason={finish_reason}")

        # 兼容不同网关/模型的结束标记
        # 说明：部分 OpenAI 兼容网关在文本已可用时也会返回 finish_reason=length
        # 因此不直接判失败，先做可用性兜底判断
        valid_finish_reason = {None, 'stop', 'end_turn', 'length'}
        if finish_reason not in valid_finish_reason:
            raise ValueError(f"AI 响应结束状态异常，finish_reason={finish_reason}")

        if finish_reason == 'length':
            logger.warning(f"AI 响应触发长度截止，已降级按可用文本返回: finish_reason={finish_reason}，{generated_message}")
            # 如遇半句，尽量截到最近一个中文句末标点，避免发出明显残句
            punctuations = ('。', '！', '？', '.', '!', '?')
            last_punc_idx = max(generated_message.rfind(p) for p in punctuations)
            if last_punc_idx > 0:
                generated_message = generated_message[:last_punc_idx + 1].strip()

            # 若仍过短，视作无效，交由模板模式兜底
            if len(generated_message) < 10:
                raise ValueError("AI 响应长度截止且内容过短，判定为不完整")

        if is_ai_refusal_response(generated_message):
            logger.warning("AI 返回拒绝/安全说明，已拦截，不会作为咨询消息使用")
            logger.warning("被拦截的 AI 回复：%s", generated_message)
            return None

        return generated_message

    except requests.exceptions.Timeout as e:
        logger.error(f"AI 对话请求超时: {e}")
        return None
    except requests.exceptions.RequestException as e:
        logger.error(f"AI 对话请求失败: {e}")
        return None
    except (ValueError, KeyError, TypeError) as e:
        logger.error(f"AI 响应解析/校验失败: {e}")
        return None
    except Exception as e:
        logger.error(f"AI 对话生成失败: {e}")
        return None

def generate_message(config, full_context):
    """
    根据配置的对话模式生成消息
    :param config: 配置字典
    :param context: 含机构标题和可能的上下文信息
    :return: 生成的消息字符串
    """
    dialogue_mode = config['dialogue_mode']['mode']
    if dialogue_mode == 'ai' or (dialogue_mode == 'hybrid' and random.random() < 0.5):
        ai_message = generate_ai_message(config, full_context)
        if ai_message: return ai_message
    # 默认或降级到模板模式
    title = random.choice(titles)            # 随机选择一条打招呼用语模板
    relative = random.choice(relatives)
    situation = random.choice(situations)
    contact_method_template = random.choice(contact_methods)
    contact_method = contact_method_template.replace("{number}", TEL_NUMBER) # 替换模板中的 {number} 为实际的电话号码 TEL_NUMBER
    greeting = random.choice(greetings)            # 随机选择一个打招呼方式
    
    return f"{greeting}{title}，{relative}{TEL_NAME}{situation}，{contact_method}。"

def process_tab(browser:Chromium, url:str, success_counter:Counter, total_len, preview_tab=None):
    """
    处理网页标签函数，增加上下文检测逻辑
    :param page: ChromiumPage对象，用于管理和操作浏览器标签页
    :param url: 网页地址
    :param success_counter: 计数器对象
    :param total_len: 总URL数量
    """
    tab = None
    tab_title = None
    sent_message = False
    try:
        if STOP_EVENT.is_set():
            return
        # tid = page.new_tab(url)
        # tab = page.get_tab(tid)
        url = url.strip()
        if preview_tab is not None:
            tab = preview_tab
            tab.get(url)
        else:
            tab = browser.new_tab(url)
        tab.wait.load_start(timeout=5)
        if STOP_EVENT.is_set():
            return
        tab_title = tab.title

        # 检测机构聊天界面上下文
        # 使用合并的CSS选择器，避免顺序查找导致的超时等待
        time.sleep(1)
        context_element = tab.ele('css:div.pc-component-chatview-wrapper, div.component-chatview-wrapper, ' \
                                  'div.msg-area-container, div.gt-merchant-bot-welcome-area-root-container', timeout=3)

        context = ""
        if context_element:
            # 显式转换为字符串以避免静态分析错误
            context = str(context_element.text).strip()

        logger.debug(context)
        # 将上下文信息整合
        full_context = {'title': tab_title, 'context': context}

        if DEBUG_MODE:
            start_gen_time = time.time()
            preview_message = generate_message(config, full_context)
            elapsed = time.time() - start_gen_time
            if preview_message:
                logger.info(
                    "[AI 调试模式] 仅预览，不会填写网页或发送消息 | 标题:%s | 耗时:%.2fs",
                    tab_title, elapsed
                )
                print(f"\n===== AI 调试预览：{tab_title} =====\n{preview_message}\n")
            else:
                logger.warning(
                    "[AI 调试模式] 未生成可用消息（接口失败或回复被拦截），本页面不发送 | 标题:%s",
                    tab_title
                )
            return
        # full_context = f"{tab_title}\n上下文：{context}" if context else tab_title

        # 合并输入框选择器
        component_input = tab.ele(
            'css:.imlp-component-newtypebox-textarea, .imlp-component-typebox-input, '
            'textarea.bot-pc-text-input-textarea',
            timeout=10
        )

        # 兼容部分机构 H5 聊天页：先展示 fake-input，点击后才渲染真实 textarea
        if not component_input:
            fake_input = tab.ele('css:div.fake-input', timeout=2)
            if fake_input:
                try:
                    fake_input.click()
                except Exception as e:
                    logger.warning('点击 fake-input 失败，尝试 JS 点击 | 标题:%s | url:%s | err:%s', tab_title, url, e)
                    try:
                        fake_input.run_js('this.click()')
                    except Exception as e2:
                        logger.warning('JS 点击 fake-input 也失败 | 标题:%s | url:%s | err:%s', tab_title, url, e2)

                time.sleep(0.5)
                component_input = tab.ele(
                    'css:div.text-input textarea, textarea.bot-pc-text-input-textarea, textarea',
                    timeout=3
                )

        if not component_input:
            logger.info('跳过：未找到输入框 | 标题:%s | url:%s', tab_title, url)
            return
            
        component_input.clear()

        if ENABLE_TITLE_DEDUP and tab_title and success_counter[tab_title] > 0:
            logger.info('跳过：命中重复标题:%s | 已留言次数:%s | url:%s', tab_title, success_counter[tab_title], url)
            return

        # 使用消息生成函数
        start_gen_time = time.time()
        template = generate_message(config, full_context)
        logger.info(f"生成消息耗时: {time.time() - start_gen_time:.2f}s\n{template}")
        if STOP_EVENT.is_set():
            return

        component_input.input(template)
        component_input.input('\n')  # 按Enter发送消息

        # 合并发送按钮选择器
        send = tab.ele(
            'css:.imlp-component-newtypebox-send, .imlp-component-typebox-send-btn, '
            'div.send-btn, div.icon.send-btn',
            timeout=5
        )

        if not send:
            logger.warning('未找到发送按钮，无法发送 | 标题:%s | url:%s', tab_title, url)
            return
        try:
            # 优先尝试普通点击，如果失败则回退
            send.click()
            sent_message = True
        except Exception as e:
            logger.warning(f"点击发送按钮失败，尝试JS点击: {e}")
            try:
                send.run_js('this.click()')
                sent_message = True
            except Exception as e2:
                logger.error(f"JS点击也失败: {e2}")
        time.sleep(2)  # 等待发送完成

    except Exception as e:
        logger.error(f"发生错误: {e}")
    finally:
        if tab and preview_tab is None:
            time.sleep(2)  # 增加延迟，确保页面处理完成
            # 非预览模式仍按原逻辑关闭本次创建的标签页
            tab.close()
            if tab_title and sent_message:
                success_counter.update([tab_title])
                logger.info(f"已留言, {len(success_counter)}/{total_len}, 标题:{tab_title}, url: {url}\n")

def _normalize_debugger_address(address):
    """将 HTTP 调试地址规范化为 DrissionPage 旧版使用的 host:port 格式。"""
    address = (address or '').strip()
    if not address:
        return ''
    if address.startswith(('ws://', 'wss://')):
        return address
    parsed = urlparse(address if '://' in address else f'http://{address}')
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        raise ValueError(f"不支持的浏览器调试地址：{address}")
    return parsed.netloc


def _validate_browser_connection(browser):
    """验证连接对象可用，但不主动创建新标签页。"""
    _ = browser.latest_tab
    return browser


def _is_windows_edge_using_user_data(user_data_dir):
    """
    检查目标 Edge user-data-dir 是否被现有 Edge 进程占用。
    不能只依赖 SingletonLock：Windows 上该文件并非可靠的唯一判据。
    对默认 Edge 用户目录，未显式指定 --user-data-dir 的 msedge.exe
    也视为正在使用该目录。
    """
    if os.name != 'nt' or not user_data_dir:
        return False

    target_dir = os.path.normcase(os.path.normpath(os.path.abspath(user_data_dir)))
    default_dir = os.path.normcase(os.path.normpath(os.path.join(
        os.environ.get('LOCALAPPDATA', ''),
        'Microsoft', 'Edge', 'User Data'
    )))
    is_default_dir = bool(os.environ.get('LOCALAPPDATA')) and target_dir == default_dir

    try:
        script = (
            "$items = Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\"; "
            "foreach ($item in $items) { "
            "if ($item.CommandLine) { $item.CommandLine } else { '<NO_COMMAND_LINE>' } }"
        )
        result = subprocess.run(
            ['powershell', '-NoProfile', '-NonInteractive', '-Command', script],
            capture_output=True,
            text=True,
            timeout=8,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        )
        if result.returncode != 0:
            raise RuntimeError((result.stderr or '').strip() or 'PowerShell 查询进程失败')

        for command_line in (result.stdout or '').splitlines():
            command_line = command_line.strip()
            if not command_line:
                continue

            match = re.search(
                r'--user-data-dir(?:=|\\s+)(?:"([^"]+)"|(\\S+))',
                command_line,
                re.IGNORECASE
            )
            if match:
                process_dir = match.group(1) or match.group(2)
                process_dir = os.path.normcase(os.path.normpath(os.path.abspath(
                    os.path.expandvars(process_dir.strip('"'))
                )))
                if process_dir == target_dir:
                    return True
            elif is_default_dir:
                # 未显式指定用户目录的 Edge 进程使用默认 User Data。
                return True
            elif command_line == '<NO_COMMAND_LINE>' and is_default_dir:
                return True

        return False

    except Exception as e:
        logger.warning('无法精确查询 Edge 进程的用户目录参数：%s', e)
        # 查询能力不可用时采用保守策略：若存在 Edge 进程且目标是默认目录，
        # 就不尝试启动第二个实例，避免 DrissionPage 再等待 30 秒后失败。
        if is_default_dir:
            try:
                result = subprocess.run(
                    ['tasklist', '/FI', 'IMAGENAME eq msedge.exe', '/NH'],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)
                )
                return 'msedge.exe' in ((result.stdout or '') + (result.stderr or '')).lower()
            except Exception:
                return True
        return True

def _find_free_local_port():
    """取得当前可绑定的本机临时端口，供备用浏览器启动使用。"""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def connect_or_launch_browser():
    """
    优先使用已知 WS 地址接管浏览器。
    旧版 HTTP 接管保留，但先用短超时探测 /json/version；
    若端点明确返回 404/无效响应，不再让 DrissionPage 对同一端口轮询 30 秒。
    """
    chrome_config = config.get('browser', {}).get('chrome_options', {})
    configured_address = chrome_config.get(
        'debugger_address',
        config.get('browser', {}).get('debugger_address', '127.0.0.1:9222')
    )
    configured_address = str(configured_address or '').strip()

    legacy_http_address = ''
    ws_candidates = []

    if configured_address:
        if configured_address.startswith(('ws://', 'wss://')):
            ws_candidates.append(('WebSocket 配置地址', configured_address))
            parsed_ws = urlparse(configured_address)
            if parsed_ws.hostname and parsed_ws.port:
                legacy_http_address = f'{parsed_ws.hostname}:{parsed_ws.port}'
        else:
            try:
                legacy_http_address = _normalize_debugger_address(configured_address)
            except ValueError as e:
                logger.warning('%s', e)

    # DevToolsActivePort 提供的 WS 地址优先于 HTTP 兼容入口。
    if USER_DATA_DIR:
        active_port_file = os.path.join(USER_DATA_DIR, 'DevToolsActivePort')
        try:
            with open(active_port_file, 'r', encoding='utf-8') as active_file:
                active_lines = [line.strip() for line in active_file if line.strip()]
            if len(active_lines) >= 2:
                active_port = int(active_lines[0])
                websocket_path = active_lines[1]
                if websocket_path.startswith('/devtools/browser/'):
                    ws_candidates.append((
                        'DevToolsActivePort WS',
                        f'ws://127.0.0.1:{active_port}{websocket_path}'
                    ))
                else:
                    logger.warning('DevToolsActivePort 中的 WS 路径格式不正确：%s', websocket_path)
            else:
                logger.warning('DevToolsActivePort 文件内容不完整：%s', active_port_file)
        except FileNotFoundError:
            logger.info('未找到 DevToolsActivePort 文件：%s', active_port_file)
        except (OSError, ValueError) as e:
            logger.warning('读取 DevToolsActivePort 失败：%s', e)

    attempted = set()
    for source, address in ws_candidates:
        if not address or address in attempted:
            continue
        attempted.add(address)
        attempt_started = time.perf_counter()
        try:
            logger.info('开始浏览器接管 | 方式:%s | 地址:%s', source, address)
            connect_started = time.perf_counter()
            browser = Chromium(addr_or_opts=address)
            logger.info(
                '浏览器连接对象创建耗时 | 方式:%s | %.2fs',
                source, time.perf_counter() - connect_started
            )
            validate_started = time.perf_counter()
            _validate_browser_connection(browser)
            logger.info(
                '浏览器连接验证耗时 | 方式:%s | %.2fs | 总耗时:%.2fs',
                source, time.perf_counter() - validate_started,
                time.perf_counter() - attempt_started
            )
            logger.info('成功接管已启动的浏览器 | 方式:%s | 地址:%s', source, address)
            return browser
        except Exception as e:
            logger.warning(
                '浏览器 WS 接管失败 | 方式:%s | 地址:%s | 耗时:%.2fs | 错误:%s',
                source, address, time.perf_counter() - attempt_started, e
            )

    # 对 HTTP 入口先做短超时探测。DrissionPage 旧接口在端口占用但
    # /json/version 不可用时，会在内部持续轮询，导致约 30 秒等待。
    http_ws_address = ''
    http_probe_valid = False
    if legacy_http_address:
        try:
            probe_started = time.perf_counter()
            response = requests.get(
                f'http://{legacy_http_address}/json/version',
                timeout=(1, 1),
                proxies={"http": "", "https": ""}
            )
            response.raise_for_status()
            payload = response.json()
            http_ws_address = payload.get('webSocketDebuggerUrl') or ''
            http_probe_valid = bool(http_ws_address)
            logger.info(
                'HTTP 调试端点探测完成 | 有效:%s | 耗时:%.2fs',
                http_probe_valid, time.perf_counter() - probe_started
            )
        except Exception as e:
            logger.info('HTTP 调试端点探测失败，跳过旧版 HTTP 接管：%s', e)

    # 标准 discovery 得到的 WS 也走 WS 接口，不让 HTTP 旧接口先阻塞。
    if http_ws_address and http_ws_address not in attempted:
        attempt_started = time.perf_counter()
        try:
            logger.info('开始 HTTP discovery WS 接管 | 地址:%s', http_ws_address)
            browser = Chromium(addr_or_opts=http_ws_address)
            _validate_browser_connection(browser)
            logger.info(
                '成功接管已启动的浏览器 | 方式:HTTP discovery WS | 总耗时:%.2fs',
                time.perf_counter() - attempt_started
            )
            return browser
        except Exception as e:
            logger.warning(
                'HTTP discovery WS 接管失败 | 地址:%s | 耗时:%.2fs | 错误:%s',
                http_ws_address, time.perf_counter() - attempt_started, e
            )

    # 仅当 HTTP 端点确实提供标准 DevTools JSON 时，才调用旧版 host:port 接口。
    # 对 404/非 JSON 服务直接跳过，避免触发 DrissionPage 内部约 30 秒轮询。
    if legacy_http_address and http_probe_valid:
        attempt_started = time.perf_counter()
        try:
            logger.info('开始旧版 HTTP 兼容接管 | 地址:%s', legacy_http_address)
            browser = Chromium(addr_or_opts=legacy_http_address)
            _validate_browser_connection(browser)
            logger.info(
                '成功接管已启动的浏览器 | 方式:HTTP 兼容地址 | 总耗时:%.2fs',
                time.perf_counter() - attempt_started
            )
            return browser
        except Exception as e:
            logger.warning(
                '旧版 HTTP 接管失败 | 地址:%s | 耗时:%.2fs | 错误:%s',
                legacy_http_address, time.perf_counter() - attempt_started, e
            )

    # 不能在仍被 Edge 占用的同一用户数据目录上启动第二个实例。
    # Edge 会把新启动请求交给已有进程，后者通常不会接管新调试端口，
    # DrissionPage 随后等待 browser_connect_timeout（默认 30 秒）并报连接失败。
    if USER_DATA_DIR and _is_windows_edge_using_user_data(USER_DATA_DIR):
        raise RuntimeError(
            '无法启动备用 Edge：配置的用户数据目录被运行中的 msedge.exe 占用。'
            '同一 Edge 用户数据目录不能供两个浏览器进程使用。'
            f' 用户数据目录：{USER_DATA_DIR}'
        )

    # 所有接管方式失败后启动备用浏览器。显式指定合法的 host:port，
    # 不继承 DrissionPage 全局 configs.ini 中存在的残缺 address。
    if use_auto_port:
        fallback_port = 'auto'
    else:
        fallback_port = _find_free_local_port()
        co.set_local_port(fallback_port)
    co.set_argument('--disable-extensions')
    co.set_argument('--no-first-run')
    co.set_argument('--no-default-browser-check')
    logger.info(
        '现有浏览器接管失败，准备启动备用 Chromium 实例 | 本地端口:%s | 用户目录:%s',
        fallback_port, USER_DATA_DIR or '(DrissionPage 默认目录)'
    )
    launch_started = time.perf_counter()
    try:
        browser = Chromium(addr_or_opts=co)
        _validate_browser_connection(browser)
    except Exception:
        logger.exception(
            '备用浏览器启动失败 | 端口:%s | 用户目录:%s',
            fallback_port, USER_DATA_DIR or '(DrissionPage 默认目录)'
        )
        raise
    logger.info('备用浏览器启动并连接成功 | 耗时:%.2fs', time.perf_counter() - launch_started)
    return browser

def iterate_api(file_path):
    """
    迭代处理API函数
    - 创建 ChromiumPage 对象（page）用于管理和操作浏览器标签页
    - 打开百度页面并等待加载开始
    - 读取文件中的所有 URL，并计算总长度（total_len）
    - 初始化成功计数器 success_count
    - 如果开启ENABLE_OTP则循环遍历执行 process_tab 函数，否则使用线程池并发执行 process_tab 函数
    :param file_path: API文件路径
    """

    browser = connect_or_launch_browser()
    page = browser.latest_tab

    try:
        page.get(BAIDU_URL)
        page.wait.load_start(timeout=5)
        with open(file_path, 'r', encoding='utf-8') as file:
            raw_urls = file.readlines()
    except KeyboardInterrupt:
        STOP_EVENT.set()
        logger.info("启动阶段检测到中断（Ctrl+C）")
        raise

    urls = prepare_target_urls(raw_urls)
    if len(urls) == 0:
        logger.warning('未读取到可用链接，流程结束')
        return

    # 读取已访问的URL记录
    visited_file = 'visited_urls.txt'
    visited_urls = set()
    if os.path.exists(visited_file):
        with open(visited_file, 'r', encoding='utf-8') as f:
            visited_urls = set(line.strip() for line in f if line.strip())

    # 过滤掉已访问的URL
    remaining_urls = [url for url in urls if url not in visited_urls]
    logger.info(f"总链接数: {len(urls)}, 已访问: {len(visited_urls)}, 剩余: {len(remaining_urls)}")

    if not remaining_urls:
        logger.info("所有链接已处理完毕，重置访问记录...")
        # 这里选择清空记录，以便下次重新开始
        if os.path.exists(visited_file):
            os.remove(visited_file)
        visited_urls.clear()
        remaining_urls = urls

    # 保留随机性：只对“剩余链接”随机打乱
    random.shuffle(remaining_urls)
    total_len = len(remaining_urls)
    success_counter = Counter()

    logger.info("运行中可在终端按 Ctrl+C 或按键 'q' 请求停止（通常在当前链接处理结束后生效）\n")

    # 断点续传策略：在开始处理某个 url 前就写入 visited_file，确保中断后不重复
    # 如果您希望“只有真正发送成功才算访问过”，可把写入逻辑移动到 process_tab 成功后。
    try:
        with open(visited_file, 'a', encoding='utf-8') as vf:
            for url in remaining_urls:
                # 非阻塞按键检测：按 q 立即请求停止
                if msvcrt is not None and msvcrt.kbhit():
                    key = msvcrt.getwch()
                    if str(key).lower() == 'q':
                        STOP_EVENT.set()

                if STOP_EVENT.is_set():
                    logger.info("收到停止请求，将在安全点退出")
                    break

                url = (url or '').strip()
                if not url:
                    continue

                if not DEBUG_MODE and url not in visited_urls:
                    vf.write(url + '\n')
                    vf.flush()
                    visited_urls.add(url)

                process_tab(
                    browser, url, success_counter, total_len,
                    preview_tab=page if DEBUG_MODE else None
                )
                if DEBUG_MODE:
                    # 调试模式默认只检查一个页面，避免误触发大量 API 请求。
                    break

    except KeyboardInterrupt:
        STOP_EVENT.set()
        logger.info("检测到中断（Ctrl+C），已保存进度")
        raise  # 重新抛出异常以便外层捕获

if __name__ == '__main__':
    if TEL_NUMBER.isdigit():
        try:
            start_time = time.time()
            iterate_api('api.txt')
            end_time = time.time()
            logger.info(f"结束！总耗时: {end_time - start_time} seconds")
        except KeyboardInterrupt:
            logger.info("用户手动终止程序")
    else:
        logger.error("请先设置手机号码")

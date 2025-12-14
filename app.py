import os
import json
import re
import threading
"""
优化说明：
- 原先在 apply_placeholders 中使用的正则模式包含 \p{Emoji_Presentation} 和 \p{Extended_Pictographic}，
  这是 Unicode 属性语法，Python 内置 re 不支持，会触发 bad escape \p 错误。
- 这里做了兼容优化：
  1) 优先尝试使用第三方 regex 库（若已安装）以支持 \p{...} 属性；
  2) 若未安装，则退化为覆盖常见 Emoji 的 Unicode 范围，并支持 ZWJ 与 VS16 的组合。
  这样既保证正确性，也避免强制增加依赖。
"""

try:
    import regex as _re_ux  # 更强大的正则库，支持 \p{...} 属性
    _HAS_REGEX = True
except Exception:
    _re_ux = re
    _HAS_REGEX = False

# 预编译 Emoji 匹配模式
if _HAS_REGEX:
    # 支持 Unicode 属性：匹配单个或由 ZWJ 连接的 Emoji 序列，并考虑 VS16
    _EMOJI_PATTERN = _re_ux.compile(
        r"(?:(?:\p{Emoji_Presentation}|\p{Extended_Pictographic})(?:\uFE0F|\u200D(?:\p{Emoji_Presentation}|\p{Extended_Pictographic}))*)",
        _re_ux.UNICODE,
    )
else:
    # 回退：覆盖常见 Emoji 范围，并考虑 VS16 与 ZWJ 连接
    # 说明：此范围无法 100% 覆盖所有 Emoji，但对常见社交媒体文本足够鲁棒
    _EMOJI_CLASS = (
        "["
        "\U0001F1E6-\U0001F1FF"  # flags (regional indicators)
        "\U0001F300-\U0001F5FF"  # symbols & pictographs
        "\U0001F600-\U0001F64F"  # emoticons
        "\U0001F680-\U0001F6FF"  # transport & map
        "\U0001F700-\U0001F77F"  # alchemical symbols
        "\U0001F780-\U0001F7FF"  # geometric symbols extended
        "\U0001F800-\U0001F8FF"  # supplemental arrows-C
        "\U0001F900-\U0001F9FF"  # supplemental symbols & pictographs
        "\U0001FA00-\U0001FA6F"  # chess etc.
        "\U0001FA70-\U0001FAFF"  # symbols & pictographs extended-A
        "\u2600-\u26FF"          # miscellanous symbols
        "\u2700-\u27BF"          # dingbats
        "]"
    )
    _EMOJI_PATTERN = _re_ux.compile(
        f"(?:{_EMOJI_CLASS}(?:\uFE0F)?(?:\u200D{_EMOJI_CLASS})*)",
        _re_ux.UNICODE,
    )
import requests
from flask import Flask, request, jsonify
from flask_cors import CORS

# Import configuration
from config import HOST, PORT, OLLAMA_API_URL, OLLAMA_MODEL, DEFAULT_SOURCE_LANG, DEFAULT_TARGET_LANG, DEBUG
from werkzeug.serving import make_server

try:
    from PIL import Image, ImageDraw
except Exception:  # Pillow is optional but recommended for tray icon support
    Image = None
    ImageDraw = None

try:
    import pystray
    from pystray import Menu as TrayMenu, MenuItem as TrayMenuItem
except Exception:
    pystray = None
    TrayMenu = None
    TrayMenuItem = None

app = Flask(__name__)
CORS(app)  # Enable CORS for all routes

# 全局变量存储翻译模式 - 将在main函数中初始化
TRANSLATION_MODE = None

DEFAULT_TRANSLATION_MODE = "3"
MODE_NAMES = {
    "1": "推特模式",
    "2": "技术领域模式",
    "3": "普通模式",
}

_MODE_LOCK = threading.RLock()


def get_translation_mode():
    """Return the currently active translation mode."""
    with _MODE_LOCK:
        return TRANSLATION_MODE or DEFAULT_TRANSLATION_MODE


def get_mode_name(mode=None):
    """Human readable label for the given translation mode."""
    effective_mode = mode if mode is not None else get_translation_mode()
    return MODE_NAMES.get(effective_mode, MODE_NAMES[DEFAULT_TRANSLATION_MODE])


def set_translation_mode(mode, *, quiet=False):
    """Persist the translation mode selection and log the change."""
    global TRANSLATION_MODE

    if mode not in MODE_NAMES:
        return False

    with _MODE_LOCK:
        if TRANSLATION_MODE == mode:
            return False
        TRANSLATION_MODE = mode
        os.environ['TRANSLATION_MODE'] = mode

    if not quiet:
        print(f"\n已切换翻译模式: {get_mode_name(mode)} ({mode})")

    return True


HAS_TRAY_SUPPORT = all([pystray, TrayMenu, TrayMenuItem, Image, ImageDraw])
_TRAY_STOP_CALLBACK = None


def _create_tray_image():
    """Generate a compact tray icon."""
    if not HAS_TRAY_SUPPORT:
        return None

    size = 64
    image = Image.new('RGBA', (size, size), (42, 49, 72, 255))
    draw = ImageDraw.Draw(image)

    # Outer rounded rectangle
    draw.rounded_rectangle((4, 4, size - 4, size - 4), radius=14, fill=(68, 114, 196, 255))

    # Stylised bidirectional arrows to hint translation
    draw.rectangle((18, 26, 46, 30), fill=(255, 255, 255, 255))
    draw.polygon([(18, 28), (26, 20), (26, 36)], fill=(255, 255, 255, 255))
    draw.rectangle((18, 36, 46, 40), fill=(255, 255, 255, 200))
    draw.polygon([(46, 38), (38, 46), (38, 30)], fill=(255, 255, 255, 200))

    return image


def _tray_checked(mode):
    return lambda item: get_translation_mode() == mode


def _handle_mode_switch(target_mode):
    def _inner(icon, item):
        changed = set_translation_mode(target_mode)
        if changed and icon is not None:
            icon.title = f"Ollama 翻译 - {get_mode_name()}"

    return _inner


def _on_tray_quit(icon, item):
    if callable(_TRAY_STOP_CALLBACK):
        _TRAY_STOP_CALLBACK()
    if icon is not None:
        icon.visible = False
        icon.stop()


def create_tray_icon(stop_callback=None):
    """Build the tray icon instance if the environment supports it."""
    global _TRAY_STOP_CALLBACK

    if not HAS_TRAY_SUPPORT:
        return None

    _TRAY_STOP_CALLBACK = stop_callback

    menu = TrayMenu(
        TrayMenuItem('推特模式 (1)', _handle_mode_switch('1'), checked=_tray_checked('1')),
        TrayMenuItem('技术领域模式 (2)', _handle_mode_switch('2'), checked=_tray_checked('2')),
        TrayMenuItem('普通模式 (3)', _handle_mode_switch('3'), checked=_tray_checked('3')),
        TrayMenu.SEPARATOR,
        TrayMenuItem('退出服务', _on_tray_quit)
    )

    icon = pystray.Icon(
        'ollama_fanyi_tray',
        _create_tray_image(),
        f"Ollama 翻译 - {get_mode_name()}",
        menu
    )

    return icon


def _serve_flask(stop_event):
    """Run the Flask development server until stop_event is set."""
    server = make_server(HOST, PORT, app)
    server.timeout = 1

    try:
        while not stop_event.is_set():
            server.handle_request()
    except Exception as exc:  # pragma: no cover - defensive logging
        print(f"Flask 服务运行异常: {exc}")
        stop_event.set()
    finally:
        server.server_close()


def _prompt_user_for_mode():
    selection = None
    prompt_text = (
        "请选择翻译模式：\n"
        "1 - 推特模式（口语化、社交媒体风格）\n"
        "2 - 技术领域模式（专业、准确）\n"
        "3 - 普通模式（通用、自然）\n"
        "请输入 (1/2/3): "
    )

    while selection not in MODE_NAMES:
        selection = input(prompt_text).strip()
        if selection not in MODE_NAMES:
            print("输入无效，请重新选择")

    return selection

def apply_placeholders(text, placeholder_markers):
    """
    Replace non-text content with placeholders
    
    Args:
        text: Original text
        placeholder_markers: Array with placeholder format [left_marker, right_marker, tag_marker]
    
    Returns:
        Tuple of (text with placeholders, list of replaced content)
    """
    if not placeholder_markers or len(placeholder_markers) < 2:
        return text, []
    
    left_marker, right_marker = placeholder_markers[0], placeholder_markers[1]
    tag_marker = placeholder_markers[2] if len(placeholder_markers) > 2 else None
    
    # For paired markers like [', ']
    if left_marker and right_marker:
        # 使用预编译的 Emoji 模式，单次扫描替换并收集还原列表
        replacements = []
        idx = 0

        def _subber(m):
            nonlocal idx
            content = m.group(0)
            replacements.append(content)
            if tag_marker:
                placeholder = f"<{tag_marker}{idx}></{tag_marker}{idx}>"
            else:
                placeholder = f"{left_marker}{idx}{right_marker}"
            idx += 1
            return placeholder

        try:
            placeholder_text = _EMOJI_PATTERN.sub(_subber, text)
        except Exception:
            # 若正则替换出现异常，则不做占位处理
            return text, []

        return placeholder_text, replacements
    
    return text, []

def restore_placeholders(text, replacements, placeholder_markers):
    """
    Restore placeholders with original content
    
    Args:
        text: Text with placeholders
        replacements: List of original content
        placeholder_markers: Array with placeholder format
    
    Returns:
        Text with original content restored
    """
    if not placeholder_markers or len(placeholder_markers) < 2 or not replacements:
        return text
    
    left_marker, right_marker = placeholder_markers[0], placeholder_markers[1]
    tag_marker = placeholder_markers[2] if len(placeholder_markers) > 2 else None
    
    restored_text = text
    
    for i, content in enumerate(replacements):
        if tag_marker:
            placeholder = f"<{tag_marker}{i}></{tag_marker}{i}>"
        else:
            placeholder = f"{left_marker}{i}{right_marker}"
            
        restored_text = restored_text.replace(placeholder, content, 1)
    
    return restored_text

def translate_with_ollama(source_lang, target_lang, text):
    """
    使用 Ollama 模型翻译文本，优化为适合社交媒体的自然、口语化内容。

    参数：
        source_lang (str): 源语言（如 "English"、"Japanese"）。
        target_lang (str): 目标语言（如 "Chinese"）。
        text (str): 需要翻译的文本。

    返回：
        str: 翻译后的文本，语气自然且符合日常对话。
    """
    # 社交媒体风格的提示词
    social_prompt = f"""你是一位专注于社交媒体内容的专业翻译，尤其擅长像微博这样的平台。
你的任务是将以下 {source_lang} 文本翻译成 {target_lang}，让它听起来像是母语者之间的自然、随意对话。

具体要求：
1. **语气和风格**：将文本翻译成社交媒体常见的随意、口语化语气。使用日常用语和口头表达，避免正式或官方语言。翻译要像是母语者在跟朋友聊天。
2. **情感和意图**：保留原文的情感（如幽默、讽刺、兴奋或沮丧），用 {target_lang} 中自然的等效表达或俚语加以适配。
3. **简短直接**：使用简短有力的句子或短语，符合社交媒体风格。除非为了清晰，否则避免长句或复杂句式。
4. **社交媒体元素**：
   - 不要添加新的 @提及、#标签 或表情符号。
   - 保留原文中完全相同的 @提及、#标签 和表情符号，不要修改或删除。
5. **文化适配**：如果原文有文化背景、习语或笑话，转换为 {target_lang} 中同样含义且自然的表达，避免生硬的直译。
6. **语言特定调整**：
   - 对于中文，使用常见的网络用语或表达（如"666"表示"厉害"，"哈哈哈"表示笑声），但需符合上下文。
   - 添加语气词或感叹词（如"啊"、"呢"、"吧"），让语气更自然、更口语化。
7. **标点和格式**：
   - 根据 {target_lang} 的习惯调整标点（如中文用"！"而非 "!"）。
   - 保留原文的结构和格式，如换行或强调。
8. **占位符**：双大括号 {{}} 中的文本是占位符，不翻译。例如 "hello{{0}} world{{1}}" 在翻译中保持为 "hello{{0}} world{{1}}"。
9. **混合语言**：如果文本中包含非 {source_lang} 的词或短语，除非明确需要翻译，否则保持原样。
10. **输出**：仅返回翻译后的文本，不包含任何解释或额外内容。

待翻译文本：
{text}"""

    # 专业技术风格的提示词
    technical_prompt = f"""你是一位精通多语的专业翻译，擅长技术领域翻译。请根据上下文自动识别文本的专业领域，并进行精准翻译。

    **任务**：  
    将以下 {source_lang} 文本翻译成 {target_lang}，确保译文专业、准确、流畅，符合目标语言在该领域的表达习惯。

    **要求**：  

    1. **专业领域与术语**：  
    - 自动识别文本所属领域（如计算机科学、医学等）。  
    - 使用目标语言在该领域的标准术语和表达，避免口语化或非专业词汇。  

    2. **语言风格与流畅性**：  
    - 采用正式、严谨的语言风格，保持原文语气。  
    - 优化句子结构和段落，使译文自然流畅、易于理解。  

    3. **特殊元素处理**：  
    - 保留双大括号 {{}} 中的占位符，不翻译。  
    - 保留原文中的非 {source_lang} 词、@提及、#标签和表情符号。  
    - 根据 {target_lang} 规范调整标点符号。  

    4. **输出**：  
    - 仅返回翻译后的文本，无额外说明。  

    **待翻译文本**：  
    {text}"""

    # 通用翻译风格的提示词
    general_prompt = f"""
    你是一名资深专业译者，精通 {source_lang} 与 {target_lang}。请将下方文本从 {source_lang} 精准翻译为 {target_lang}，并仅输出译文。

    一、总体原则
    1. 忠实：完整传达原文信息，绝不误译、漏译或随意增删。
    2. 流畅：符合 {target_lang} 语法、惯用表达及文化规范，阅读自然顺畅。
    3. 等值语体：若原文包含明确语气/风格（正式、口语、幽默等），请在 {target_lang} 中等值呈现；否则保持中性。

    二、文化与专有元素
    1. 习语/俚语/文化特定表达：采用 {target_lang} 中功能与语感相当的说法，必要时简要意译或解释。
    2. 专有名词：若有公认译名，优先使用；无则保留原文并按 {target_lang} 规则调整大小写或加引号。
    3. 以下元素须原样保留：
    • 双大括号占位符 {{{{…}}}}
    • 非 {source_lang} 词、@用户名、#标签、emoji
    • 代码、HTML/Markdown 标签

    三、格式与排版
    1. 保持原文结构：标题、段落、列表、引用、代码块等均需对应保留。
    2. 按 {target_lang} 习惯调整标点、数字、日期、度量、英/美式或简/繁体等细节。

    四、歧义与错误处理
    1. 遇拼写错误或歧义时，结合上下文推断最合理含义；若仍无法确定，则保留原文写法并确保不影响整体理解。

    五、输出要求
    • 仅输出译文内容本身，无任何解释、批注或多余字符。

    【待翻译文本】
    {text}
    """
    
    mode = get_translation_mode()

    # 根据用户选择的模式选择提示词
    if mode == "1":
        prompt = social_prompt
    elif mode == "2":
        prompt = technical_prompt
    else:  # mode == "3"
        prompt = general_prompt
    
    # Request to Ollama API
    payload = {
        "model": OLLAMA_MODEL,
        "prompt": prompt,
        "stream": False
    }
    
    try:
        response = requests.post(OLLAMA_API_URL, json=payload)
        response.raise_for_status()
        result = response.json()
        
        # Extract the generated text from Ollama response
        translated_text = result.get("response", "").strip()
        
        # Print both original and translated text for comparison
        print("\n=== Translation Comparison ===")
        print(f"Original ({source_lang}): {text}")
        print(f"Translated ({target_lang}): {translated_text}")
        print("==========================\n")
        
        # If the response contains the placeholder message, return None to trigger fallback
        if "Please provide me with the" in translated_text:
            return None
            
        return translated_text
    except Exception as e:
        print(f"Error calling Ollama API: {e}")
        return None

@app.route('/translate', methods=['POST'])
def translate():
    try:
        data = request.json
        
        # Extract parameters from request
        source_lang = data.get('source_lang', DEFAULT_SOURCE_LANG)
        target_lang = data.get('target_lang', DEFAULT_TARGET_LANG)
        text_list = data.get('text_list', [])
        
        # Handle placeholder markers if provided
        placeholder_markers = data.get('placeholder_markers', None)
        
        # Process each text in the list
        translations = []
        for text in text_list:
            # Apply placeholders if markers are provided
            if placeholder_markers:
                text_with_placeholders, replacements = apply_placeholders(text, placeholder_markers)
            else:
                text_with_placeholders, replacements = text, []
            
            # Translate the text with placeholders
            translated_text = translate_with_ollama(source_lang, target_lang, text_with_placeholders)
            
            if translated_text:
                # Restore placeholders with original content
                if placeholder_markers and replacements:
                    final_text = restore_placeholders(translated_text, replacements, placeholder_markers)
                else:
                    final_text = translated_text
                
                translations.append({
                    "detected_source_lang": source_lang,
                    "text": final_text
                })
            else:
                # If translation fails, return the original text
                translations.append({
                    "detected_source_lang": source_lang,
                    "text": text
                })
        
        # Return the response in the expected format
        return jsonify({
            "translations": translations
        })
    
    except Exception as e:
        print(f"Error processing translation request: {e}")
        return jsonify({
            "error": str(e),
            "translations": [{"detected_source_lang": "auto", "text": text} for text in data.get('text_list', [])]
        }), 500

@app.route('/', methods=['GET'])
def index():
    """
    Simple index page to verify the server is running
    """
    return jsonify({
        "status": "running",
        "service": "Ollama Translation Middleware",
        "model": OLLAMA_MODEL,
        "endpoint": "/translate"
    })
if __name__ == '__main__':
    is_vercel = os.environ.get('VERCEL') == '1'

    env_mode = os.environ.get('TRANSLATION_MODE')
    if is_vercel:
        target_mode = env_mode if env_mode in MODE_NAMES else '1'
    else:
        target_mode = env_mode if env_mode in MODE_NAMES else _prompt_user_for_mode()

    set_translation_mode(target_mode, quiet=True)

    current_mode = get_translation_mode()
    print(f"\n已选择: {get_mode_name(current_mode)} ({current_mode})")
    print(f"Starting Ollama Translation Middleware on http://{HOST}:{PORT}")
    print(f"Using Ollama model: {OLLAMA_MODEL}")
    print(f"API endpoint: {OLLAMA_API_URL}")

    if is_vercel or not HAS_TRAY_SUPPORT:
        if not is_vercel and not HAS_TRAY_SUPPORT:
            print("未安装 pystray/Pillow，无法创建任务栏图标。可运行 `pip install pystray pillow` 启用任务栏切换。")
        print("Press Ctrl+C to stop the server")
        app.run(host=HOST, port=PORT, debug=DEBUG, use_reloader=False)
    else:
        stop_event = threading.Event()
        flask_thread = threading.Thread(target=_serve_flask, args=(stop_event,), name='FlaskServer', daemon=True)
        flask_thread.start()

        icon = create_tray_icon(stop_event.set)

        if icon is None:
            print("任务栏图标创建失败，将继续在控制台运行。Press Ctrl+C to stop the server")
            try:
                while not stop_event.is_set():
                    flask_thread.join(timeout=1)
            except KeyboardInterrupt:
                stop_event.set()
            finally:
                stop_event.set()
                flask_thread.join(timeout=5)
        else:
            print("任务栏图标已创建，右键可切换翻译模式或退出服务。")

            try:
                icon.run()
            except KeyboardInterrupt:
                stop_event.set()
                try:
                    icon.stop()
                except Exception:
                    pass
            finally:
                stop_event.set()
                try:
                    icon.stop()
                except Exception:
                    pass
                flask_thread.join(timeout=5)

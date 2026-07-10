"""社内AIチャットWebアプリ 自動操作スクリプト.

既存のChromeユーザープロファイル（ログイン済みセッション）を引き継いで
Playwrightでチャット画面を操作し、prompts.txt のプロンプトを順番に投げて
レスポンスを outputs/ 配下に連番保存する。

使い方:
    python main.py                # prompts.txt を一括実行
    python main.py -p "こんにちは"  # 単発プロンプト
    python main.py --detect       # セレクタ候補の自動検出モード

要件: Python 3.10+, playwright, python-dotenv
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv
from playwright.sync_api import (
    BrowserContext,
    Error as PlaywrightError,
    Locator,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

# ---------------------------------------------------------------------------
# 設定・ロギング
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
LOG_FILE = BASE_DIR / "run.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
    ],
)
logger = logging.getLogger("chat-automation")


def default_chrome_profile_path() -> str:
    """Windows標準のChromeユーザーデータディレクトリを返す."""
    username = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    local_appdata = os.environ.get(
        "LOCALAPPDATA", rf"C:\Users\{username}\AppData\Local"
    )
    return str(Path(local_appdata) / "Google" / "Chrome" / "User Data")


@dataclass
class Settings:
    chat_url: str
    profile_path: str
    profile_directory: str
    response_timeout: float
    browser_channel: str
    prompts_file: Path
    output_dir: Path
    selectors: dict[str, list[str]] = field(default_factory=dict)
    completion: dict = field(default_factory=dict)
    send_method: str = "click"

    @classmethod
    def load(cls, config_path: Path) -> "Settings":
        load_dotenv(BASE_DIR / ".env")

        chat_url = os.environ.get("CHAT_URL", "").strip()

        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            logger.warning("config.json が見つかりません: %s（既定値で続行）", config_path)
            config = {}
        except json.JSONDecodeError as e:
            logger.error("config.json のパースに失敗しました: %s（既定値で続行）", e)
            config = {}

        selectors = config.get("selectors", {})
        # 文字列単体でも配列でも受け付ける
        for key, value in list(selectors.items()):
            if isinstance(value, str):
                selectors[key] = [value]

        return cls(
            chat_url=chat_url,
            profile_path=os.environ.get(
                "CHROME_PROFILE_PATH", default_chrome_profile_path()
            ),
            profile_directory=os.environ.get("CHROME_PROFILE_DIRECTORY", "Default"),
            response_timeout=float(os.environ.get("RESPONSE_TIMEOUT", "60")),
            browser_channel=os.environ.get("BROWSER_CHANNEL", "chrome"),
            prompts_file=Path(os.environ.get("PROMPTS_FILE", BASE_DIR / "prompts.txt")),
            output_dir=Path(os.environ.get("OUTPUT_DIR", BASE_DIR / "outputs")),
            selectors=selectors,
            completion=config.get("completion", {}),
            send_method=config.get("send_method", "click"),
        )


# ---------------------------------------------------------------------------
# ブラウザ制御
# ---------------------------------------------------------------------------


def launch_browser(pw, settings: Settings) -> BrowserContext:
    """既存Chromeプロファイルを引き継いだ永続コンテキストを起動する."""
    profile_path = Path(settings.profile_path)
    if not profile_path.exists():
        raise FileNotFoundError(
            f"Chromeプロファイルが見つかりません: {profile_path}\n"
            "  .env の CHROME_PROFILE_PATH を確認してください。"
        )

    args = [f"--profile-directory={settings.profile_directory}"]
    launch_kwargs: dict = {
        "user_data_dir": str(profile_path),
        "headless": False,  # ログイン済みセッションの確認・SSO対応のため常に表示
        "args": args,
    }
    if settings.browser_channel and settings.browser_channel != "chromium":
        launch_kwargs["channel"] = settings.browser_channel

    logger.info(
        "ブラウザ起動: channel=%s profile=%s (%s)",
        settings.browser_channel,
        profile_path,
        settings.profile_directory,
    )
    try:
        return pw.chromium.launch_persistent_context(**launch_kwargs)
    except PlaywrightError as e:
        if "ProcessSingleton" in str(e) or "user data directory is already in use" in str(e):
            raise RuntimeError(
                "Chromeプロファイルが使用中です。起動中のChromeをすべて終了してから"
                "再実行してください。"
            ) from e
        raise


def find_first(page: Page, candidates: list[str], *, visible: bool = True) -> Locator | None:
    """候補セレクタを先頭から試し、最初にヒットした要素のLocatorを返す."""
    for selector in candidates:
        try:
            locator = page.locator(selector).first
            if locator.count() == 0:
                continue
            if visible and not locator.is_visible():
                continue
            return locator
        except PlaywrightError:
            continue
    return None


def get_response_text(page: Page, settings: Settings) -> str:
    """最新のレスポンスメッセージのテキストを取得する."""
    for selector in settings.selectors.get("response_messages", []):
        try:
            locator = page.locator(selector)
            count = locator.count()
            if count > 0:
                return locator.nth(count - 1).inner_text().strip()
        except PlaywrightError:
            continue
    return ""


def is_send_button_ready(page: Page, settings: Settings) -> bool:
    button = find_first(page, settings.selectors.get("send_button", []))
    if button is None:
        return False
    try:
        return button.is_enabled()
    except PlaywrightError:
        return False


def is_loading_visible(page: Page, settings: Settings) -> bool:
    for selector in settings.selectors.get("loading_indicator", []):
        try:
            locator = page.locator(selector).first
            if locator.count() > 0 and locator.is_visible():
                return True
        except PlaywrightError:
            continue
    return False


def wait_for_completion(page: Page, settings: Settings) -> None:
    """ストリーミングレスポンスの完了を待つ.

    config.json の completion.strategies で指定された方式を併用する:
      - send_button_enabled: 送信ボタンが再度クリッカブルになった
      - loading_hidden:      ローディングインジケータが消えた
      - text_stable:         レスポンステキストが一定時間変化しない（フォールバック）
    いずれかが成立した時点で完了とみなす。タイムアウトで TimeoutError を送出。
    """
    completion = settings.completion
    strategies = completion.get(
        "strategies", ["send_button_enabled", "loading_hidden", "text_stable"]
    )
    poll = float(completion.get("poll_interval_seconds", 0.5))
    stable_needed = float(completion.get("text_stable_seconds", 3.0))

    deadline = time.monotonic() + settings.response_timeout

    # 送信直後は「まだ生成が始まっていない」誤検出を避けるため、
    # ローディング表示 or テキスト変化を短時間待ってから完了判定に入る
    start_grace = time.monotonic() + 2.0
    while time.monotonic() < start_grace:
        if is_loading_visible(page, settings):
            break
        time.sleep(poll)

    last_text = get_response_text(page, settings)
    stable_since = time.monotonic()

    while time.monotonic() < deadline:
        time.sleep(poll)

        current_text = get_response_text(page, settings)
        if current_text != last_text:
            last_text = current_text
            stable_since = time.monotonic()

        loading = is_loading_visible(page, settings)

        if "send_button_enabled" in strategies and not loading:
            if is_send_button_ready(page, settings):
                logger.info("完了検出: 送信ボタンが再度クリッカブルになりました")
                return

        if "loading_hidden" in strategies and not loading and current_text:
            # ローディングが消えてテキストが存在すれば完了
            logger.info("完了検出: ローディングインジケータが消えました")
            return

        if (
            "text_stable" in strategies
            and current_text
            and time.monotonic() - stable_since >= stable_needed
        ):
            logger.info("完了検出: レスポンステキストが%.1f秒間安定しました", stable_needed)
            return

    raise TimeoutError(
        f"レスポンス完了を{settings.response_timeout}秒以内に検出できませんでした"
    )


def send_prompt(page: Page, settings: Settings, prompt: str) -> str:
    """1件のプロンプトを送信し、レスポンステキストを返す."""
    input_box = find_first(page, settings.selectors.get("input", []))
    if input_box is None:
        raise RuntimeError(
            "テキスト入力欄が見つかりません。--detect で候補を調べて "
            "config.json の selectors.input を修正してください。"
        )

    input_box.click()
    input_box.fill(prompt)

    if settings.send_method == "enter":
        input_box.press("Enter")
        logger.info("Enterキーで送信しました")
    else:
        button = find_first(page, settings.selectors.get("send_button", []))
        if button is None:
            logger.warning("送信ボタンが見つからないためEnterキー送信にフォールバック")
            input_box.press("Enter")
        else:
            button.click()
            logger.info("送信ボタンをクリックしました")

    wait_for_completion(page, settings)

    text = get_response_text(page, settings)
    if not text:
        raise RuntimeError(
            "レスポンステキストを取得できませんでした。"
            "config.json の selectors.response_messages を確認してください。"
        )
    return text


# ---------------------------------------------------------------------------
# --detect モード: セレクタ候補の自動列挙
# ---------------------------------------------------------------------------

DETECT_JS = r"""
() => {
  const describe = (el) => {
    const parts = [el.tagName.toLowerCase()];
    if (el.id) parts.push(`#${el.id}`);
    if (el.className && typeof el.className === 'string') {
      const cls = el.className.trim().split(/\s+/).slice(0, 3).join('.');
      if (cls) parts.push(`.${cls}`);
    }
    const attrs = [];
    for (const name of ['placeholder', 'aria-label', 'data-testid', 'type', 'role', 'name']) {
      const v = el.getAttribute(name);
      if (v) attrs.push(`[${name}="${v}"]`);
    }
    const rect = el.getBoundingClientRect();
    const visible = rect.width > 0 && rect.height > 0;
    return {
      selector: parts.join(''),
      attrs: attrs.join(''),
      text: (el.innerText || el.value || '').trim().slice(0, 40),
      visible,
    };
  };

  const collect = (query) =>
    Array.from(document.querySelectorAll(query)).map(describe).filter(d => d.visible);

  return {
    inputs: collect('textarea, input[type="text"], input:not([type]), [contenteditable="true"]'),
    buttons: collect('button, [role="button"], input[type="submit"]'),
    loading: collect('[class*="load" i], [class*="spin" i], [class*="typing" i], [aria-busy="true"], progress'),
    messages: collect('[class*="message" i], [class*="chat" i], [class*="assistant" i], [class*="bot" i], [data-role]').slice(0, 30),
  };
}
"""


def run_detect(settings: Settings) -> None:
    """ブラウザを開いてセレクタ候補を列挙するヘルパーモード."""
    if not settings.chat_url:
        logger.error("CHAT_URL が設定されていません。.env を確認してください。")
        sys.exit(1)

    with sync_playwright() as pw:
        context = launch_browser(pw, settings)
        page = context.pages[0] if context.pages else context.new_page()
        logger.info("ページを開いています: %s", settings.chat_url)
        page.goto(settings.chat_url, wait_until="domcontentloaded")

        input(
            "\nチャット画面が完全に表示されたら Enter を押してください "
            "（SSOログイン画面が出た場合はログインを済ませてから）... "
        )

        result = page.evaluate(DETECT_JS)

        def show(title: str, items: list[dict], config_key: str) -> None:
            print(f"\n=== {title} （config.json: selectors.{config_key}） ===")
            if not items:
                print("  （候補が見つかりませんでした）")
            for item in items:
                text = f'  text="{item["text"]}"' if item["text"] else ""
                print(f"  {item['selector']}{item['attrs']}{text}")

        show("テキスト入力欄の候補", result["inputs"], "input")
        show("ボタンの候補（送信ボタンを選んでください）", result["buttons"], "send_button")
        show("ローディングインジケータの候補", result["loading"], "loading_indicator")
        show("メッセージ表示エリアの候補", result["messages"], "response_messages")

        print(
            "\n上記の候補から適切なセレクタを選び、config.json の selectors を"
            "書き換えてください。\n属性つきセレクタ（例: textarea[placeholder=\"...\"]）"
            "の方が安定します。"
        )
        context.close()


# ---------------------------------------------------------------------------
# バッチ実行
# ---------------------------------------------------------------------------


def load_prompts(settings: Settings, single_prompt: str | None) -> list[str]:
    if single_prompt:
        return [single_prompt]
    prompts_file = settings.prompts_file
    if not prompts_file.exists():
        logger.error("プロンプトファイルが見つかりません: %s", prompts_file)
        sys.exit(1)
    lines = prompts_file.read_text(encoding="utf-8").splitlines()
    prompts = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    if not prompts:
        logger.error("プロンプトファイルに有効な行がありません: %s", prompts_file)
        sys.exit(1)
    return prompts


def run_batch(settings: Settings, single_prompt: str | None) -> None:
    if not settings.chat_url:
        logger.error("CHAT_URL が設定されていません。.env を確認してください。")
        sys.exit(1)

    prompts = load_prompts(settings, single_prompt)
    settings.output_dir.mkdir(parents=True, exist_ok=True)

    succeeded = 0
    failed = 0

    with sync_playwright() as pw:
        context = launch_browser(pw, settings)
        page = context.pages[0] if context.pages else context.new_page()
        logger.info("ページを開いています: %s", settings.chat_url)
        page.goto(settings.chat_url, wait_until="domcontentloaded")
        # 初回レンダリング・リダイレクト完了待ち
        page.wait_for_load_state("networkidle", timeout=30_000)

        for index, prompt in enumerate(prompts, start=1):
            output_path = settings.output_dir / f"{index:03d}.txt"
            logger.info("--- [%d/%d] プロンプト送信: %s", index, len(prompts), prompt[:60])
            try:
                response = send_prompt(page, settings, prompt)
            except (PlaywrightTimeoutError, TimeoutError, RuntimeError, PlaywrightError) as e:
                failed += 1
                logger.error("[%d/%d] 失敗: %s（次のプロンプトへ進みます）", index, len(prompts), e)
                output_path.write_text(
                    f"# ERROR\n# prompt: {prompt}\n# error: {e}\n", encoding="utf-8"
                )
                continue

            print(f"\n===== レスポンス [{index:03d}] =====\n{response}\n")
            output_path.write_text(response + "\n", encoding="utf-8")
            logger.info("[%d/%d] 保存しました: %s", index, len(prompts), output_path)
            succeeded += 1

        context.close()

    logger.info("完了: 成功 %d 件 / 失敗 %d 件（出力先: %s）", succeeded, failed, settings.output_dir)
    if failed:
        sys.exit(2)


# ---------------------------------------------------------------------------
# エントリポイント
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Playwrightで社内AIチャットWebアプリを自動操作する"
    )
    parser.add_argument(
        "--detect",
        action="store_true",
        help="ブラウザを開いてセレクタ候補を自動列挙するヘルパーモード",
    )
    parser.add_argument(
        "-p",
        "--prompt",
        help="単発プロンプトを指定して実行（prompts.txt の代わり）",
    )
    parser.add_argument(
        "--config",
        default=str(BASE_DIR / "config.json"),
        help="セレクタ設定ファイルのパス（デフォルト: config.json）",
    )
    args = parser.parse_args()

    settings = Settings.load(Path(args.config))

    try:
        if args.detect:
            run_detect(settings)
        else:
            run_batch(settings, args.prompt)
    except KeyboardInterrupt:
        logger.info("中断されました")
        sys.exit(130)
    except Exception:
        logger.exception("予期しないエラーで終了しました")
        sys.exit(1)


if __name__ == "__main__":
    main()

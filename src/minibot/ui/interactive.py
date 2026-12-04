"""Interactive UI utilities: vim editor and arrow-key selector."""

from __future__ import annotations

import os
import subprocess
import tempfile
from typing import Any, Callable, Sequence


def edit_in_vim(initial_content: str) -> str | None:
    """Open ``$EDITOR`` (default ``vim``) with *initial_content*.

    Returns the edited text, or ``None`` if the user quit without saving
    (detected by checking whether the file was modified).
    """
    editor = os.environ.get("EDITOR", "vim")
    with tempfile.NamedTemporaryFile(
        suffix=".md", mode="w", delete=False, encoding="utf-8",
    ) as tmp:
        tmp.write(initial_content)
        tmp_path = tmp.name

    original_mtime = os.path.getmtime(tmp_path)
    try:
        subprocess.run([editor, tmp_path], check=True)
        if os.path.getmtime(tmp_path) == original_mtime:
            return None
        with open(tmp_path, encoding="utf-8") as f:
            return f.read()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


async def _run_menu[Item](
    items: Sequence[Item],
    *,
    render_fn: Callable[[Item, int, int], str],
    enter_label: str,
    heading: str = "",
    on_toggle: Callable[[Item], Any] | None = None,
    custom_index: int | None = None,
) -> Item | None:
    from prompt_toolkit import Application
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import Layout
    from prompt_toolkit.layout.containers import Window
    from prompt_toolkit.layout.controls import FormattedTextControl

    if not items:
        return None

    cursor = 0
    hint = f"\n↑↓ navigate  Enter {enter_label}"
    if custom_index is not None:
        hint += "  Tab custom answer"
    hint += "  q/Esc exit"

    def get_text() -> list[tuple[str, str]]:
        fragments = [("bold", heading + "\n\n")] if heading else []
        for index, item in enumerate(items):
            style = "bold" if index == cursor else ""
            fragments.append((style, render_fn(item, index, cursor) + "\n"))
        fragments.append(("class:hint", hint))
        return fragments

    keys = KeyBindings()

    @keys.add("up")
    def move_up(event: Any) -> None:
        nonlocal cursor
        cursor = max(0, cursor - 1)

    @keys.add("down")
    def move_down(event: Any) -> None:
        nonlocal cursor
        cursor = min(len(items) - 1, cursor + 1)

    if on_toggle is None:
        @keys.add("enter")
        def choose(event: Any) -> None:
            event.app.exit(result=items[cursor])
    else:
        @keys.add("enter")
        async def toggle(event: Any) -> None:
            result = on_toggle(items[cursor])
            if hasattr(result, "__await__"):
                await result

    if custom_index is not None:
        @keys.add("tab")
        def choose_custom(event: Any) -> None:
            if cursor == custom_index:
                event.app.exit(result=items[cursor])

    @keys.add("q")
    @keys.add("escape")
    def quit_menu(event: Any) -> None:
        event.app.exit(result=None)

    app: Application[Item | None] = Application(
        layout=Layout(Window(FormattedTextControl(get_text))),
        key_bindings=keys,
        full_screen=False,
    )
    return await app.run_async()


async def interactive_select[Item](
    items: Sequence[Item],
    *,
    render_fn: Callable[[Item, int, int], str],
    on_toggle: Callable[[Item], Any],
) -> None:
    """Toggle items with Enter until the user presses q or Esc."""
    await _run_menu(items, render_fn=render_fn, enter_label="toggle", on_toggle=on_toggle)


async def interactive_choice[Item](
    items: Sequence[Item],
    *,
    render_fn: Callable[[Item, int, int], str],
) -> Item | None:
    """Return the item chosen with Enter, or None when cancelled."""
    return await _run_menu(items, render_fn=render_fn, enter_label="select")


async def interactive_pick_option_or_custom(
    prompt: str,
    options: Sequence[dict[str, str]],
    *,
    allow_free_text: bool = True,
) -> dict[str, str] | None:
    """Return the chosen option or a request to prompt for custom text."""
    entries = [
        {"kind": "option", "label": str(item.get("label") or ""), "value": str(item.get("value") or "")}
        for item in options
        if str(item.get("label") or "").strip() and str(item.get("value") or "").strip()
    ]
    custom_index = None
    if allow_free_text:
        custom_index = len(entries)
        entries.append({"kind": "custom_prompt"})

    def show_option(item: dict[str, str], index: int, cursor: int) -> str:
        arrow = "▸ " if index == cursor else "  "
        return arrow + item.get("label", "Custom answer...")

    return await _run_menu(
        entries, render_fn=show_option, enter_label="submit", heading=prompt, custom_index=custom_index,
    )

"""Strict check that a message is valid for Telegram's HTML parse mode (an invalid one is never delivered)."""
import re

TAG = re.compile(r"<(/?)(b|i|u|s|code|pre|blockquote)( expandable)?>")


def assert_html(text):
    rest = TAG.sub("", text)
    assert "<" not in rest and ">" not in rest, text
    assert "&" not in re.sub(r"&(lt|gt|amp|quot|#\d+|#x[0-9a-fA-F]+);", "", rest), text
    stack = []
    for close, name, _ in TAG.findall(text):
        if close:
            assert stack and stack.pop() == name, text
        else:
            assert not (stack and stack[-1] in ("code", "pre")), text
            assert not (name == "blockquote" and name in stack), text
            stack.append(name)
    assert not stack, text
    assert 1 <= len(text) <= 4096

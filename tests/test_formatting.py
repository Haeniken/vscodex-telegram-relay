import unittest

from relay.formatting import format_parts, literal, rich_message


class FormattingTest(unittest.TestCase):
    def checked(self, source, expected, limit=3800):
        chunks = format_parts(source, limit)
        self.assertEqual("".join(text for text, _ in chunks), expected)
        found = []
        for text, entities in chunks:
            raw = text.encode("utf-16-le")
            self.assertTrue(text.strip())
            self.assertLessEqual(len(raw), 2 * limit)
            self.assertLessEqual(len(entities), 100)
            previous = 0
            for entity in entities:
                begin = entity["offset"]
                end = begin + entity["length"]
                self.assertGreaterEqual(begin, previous)
                self.assertGreater(end, begin)
                self.assertLessEqual(end * 2, len(raw))
                span = raw[begin * 2:end * 2].decode("utf-16-le")
                self.assertEqual(span, span.rstrip())
                found.append((entity["type"], span))
                previous = end
        return found

    def test_native_offsets(self):
        src = "# 🌙 Задачи\n- **Дело 🐱** и `id`\n> Ответ\n[сайт](https://example.org/a?q=1#h)"
        expected = "🌙 Задачи\n• Дело 🐱 и id\nОтвет\nсайт"
        spans = self.checked(src, expected)
        self.assertEqual(spans, [("bold", "🌙 Задачи"), ("bold", "Дело 🐱"), ("code", "id"),
                                 ("blockquote", "Ответ"), ("text_link", "сайт")])
        self.assertEqual(format_parts(src)[0][1][-1]["url"], "https://example.org/a?q=1#h")

    def test_literal_and_dynamic_header(self):
        title = r"**A** \path [item](https://example.org) ++ ~ ✨ `text`"
        text = f"{title}\n# Имя\n- Команда\n> Цитата\n```sql\nhello\n```"
        self.assertEqual(self.checked(literal(text), text), [])
        self.assertEqual(self.checked("**" + literal(title) + "**", title), [("bold", title)])

    def test_links(self):
        links = ["file:///tmp/x", "tg://user?id=1", "javascript:test", "http:bad", "https://",
                 "https://example.org:90000", "https://user@127.0.0.1", "https://example.com\\oops",
                 "https://[bad", "https://exa mple.org", "https://example.org/%xy"]
        for url in links:
            source = f"[link]({url})"
            self.assertEqual(self.checked(source, source), [], url)
        self.assertEqual(self.checked("[🌐](http://example.org)", "🌐"), [("text_link", "🌐")])

    def test_bold_links_in_both_markdown_orders(self):
        url = "https://example.org/wiki/Topic_(test)?q=a%20b#part"
        for source in (f"**[Сайт 🌕]({url})**", f"[**Сайт 🌕**]({url})", f"# [Сайт 🌕]({url})"):
            with self.subTest(source=source):
                (text, entities), = format_parts(source)
                self.assertEqual(text, "Сайт 🌕")
                self.assertEqual(entities, [
                    {"type": "text_link", "url": url, "offset": 0, "length": 7},
                    {"type": "bold", "offset": 0, "length": 7}])
        text, entities = format_parts(f"**См. [тут]({url}) и [там](https://other.org)**.")[0]
        self.assertEqual(text, "См. тут и там.")
        self.assertEqual([(e["url"], text[e["offset"]:e["offset"] + e["length"]]) for e in entities
                          if e["type"] == "text_link"], [(url, "тут"), ("https://other.org", "там")])

    def test_link_in_quote_and_literal_link_examples(self):
        link = "[Сайт](https://example.org)"
        self.assertEqual(self.checked("> " + link, "│ Сайт"), [("text_link", "Сайт")])
        self.assertEqual(self.checked("`" + link + "`", link), [("code", link)])
        self.assertEqual(self.checked("**`" + link + "`**", link), [("code", link)])
        self.assertEqual(self.checked("**" + literal(link) + "**", link), [("bold", link)])
        for target in ("tg://user?id=1", "javascript:test", "https://user@example.com", "file:///tmp/x"):
            source = f"[link]({target})"
            self.assertEqual(self.checked("**" + source + "**", source), [("bold", source)])

    def test_split_bold_link_keeps_both_spans_and_entity_limit(self):
        url = "https://example.org"
        label = "🌐тест" * 100
        parts = format_parts(f"**[{label}]({url})**", 17)
        self.assertEqual("".join(t for t, _ in parts), label)
        for text, entities in parts:
            length = len(text.encode("utf-16-le")) // 2
            self.assertLessEqual(length, 17)
            self.assertEqual(entities, [{"type": "text_link", "url": url, "offset": 0, "length": length},
                                        {"type": "bold", "offset": 0, "length": length}])
        parts = format_parts("`a` " + f"**[🌐]({url})** " * 120)
        self.assertEqual("".join(t for t, _ in parts), "a " + "🌐 " * 120)
        for text, entities in parts:
            self.assertLessEqual(len(entities), 100)
            for kind in ("bold", "text_link"):
                self.assertEqual(sum(e["type"] == kind for e in entities), text.count("🌐"))

    def test_pre_split(self):
        code = 'print("**💡**")\n# comment\n' * 500
        source = "```python\n" + code + "\n```"
        spans = self.checked(source, code, 71)
        self.assertTrue(all(kind == "pre" for kind, _ in spans))
        for _, entities in format_parts(source, 71):
            self.assertEqual(entities[0]["language"], "python")

    def test_native_table_inside_reply(self):
        from relay import ui
        topic = "Тема · **буквально** [сайт](https://example.org)"
        source = ui.dialog_message({"title": "demo · " + topic},
            "**✅ Ответ**\n\nПроверка.\n\n## Что улучшить\n\n"
            "| Риск | Приоритет |\n|---|---|\n"
            "| Все устройства получают доступ после входа | 🔴 **Высокий** |\n"
            "| Срок после повторного запуска | 🟡 Средний |\n\n"
            "## Что готово\n- Выход через `/lock`\n```sh\necho 'a | b'\n```")
        message = rich_message(source)
        self.assertTrue(message["skip_entity_detection"])
        answer, quote, intro, heading, table, tail, bullet, pre = message["blocks"]
        self.assertEqual(answer["text"], {"type": "bold", "text": "✅ Ответ"})
        self.assertEqual(quote, {"type": "blockquote", "blocks": [{"type": "paragraph", "text": topic}]})
        self.assertEqual(intro["text"], "Проверка.")
        self.assertEqual(heading, {"type": "heading", "size": 2, "text": "Что улучшить"})
        self.assertEqual(table["type"], "table")
        header, first, last = table["cells"]
        self.assertEqual(header[0], {"text": "Риск", "is_header": True, "align": "left", "valign": "top"})
        self.assertEqual(first[1]["text"], ["🔴 ", {"type": "bold", "text": "Высокий"}])
        self.assertNotIn("is_header", last[0])
        self.assertEqual(last[1]["text"], "🟡 Средний")
        self.assertEqual(tail["text"], "Что готово")
        self.assertEqual(bullet["text"], ["• Выход через ", {"type": "code", "text": "/lock"}])
        self.assertEqual(pre, {"type": "pre", "language": "sh", "text": "echo 'a | b'"})

    def test_table_escapes_alignment_and_links(self):
        src = ("Name | Note | Link\r\n:---|:--:|--:\r\n"
               r"A\|B | `x | y` | [go](https://example.org)" "\r\n"
               "| C || [bad](tg://user?id=1) |\r\n\r\n"
               "| Value |\n|--|\n| <img src='https://example.org'> |")
        first, second = rich_message(src)["blocks"]
        header, row, last = first["cells"]
        self.assertEqual([cell["align"] for cell in header], ["left", "center", "right"])
        self.assertEqual(row[0]["text"], "A|B")
        self.assertEqual(row[1]["text"], {"type": "code", "text": "x | y"})
        self.assertEqual(row[2]["text"], {"type": "url", "text": "go", "url": "https://example.org"})
        self.assertEqual(last[1]["text"], "")
        self.assertEqual(last[2]["text"], "[bad](tg://user?id=1)")
        self.assertEqual(second["cells"][1][0]["text"], "<img src='https://example.org'>")

    def test_tables_exclude_literal_and_code(self):
        table = "| Name | Status |\n| --- | --- |\n| web | ok |"
        fenced = "```md\n" + table + "\n```"
        self.assertEqual(self.checked(fenced, table), [("pre", table)])
        self.assertEqual(self.checked(literal(table), table), [])
        indented = "\n".join("    " + line for line in table.splitlines())
        for src in (fenced, fenced[:-3], literal(table), indented, "a | b\nc | d", "x | y\n---|---|---",
                    "note `a | b`\n--|--", "A | B\n1 | 2\nx | y"):
            self.assertIsNone(rich_message(src), src)

    def test_table_limit_fallback_keeps_cells_and_utf16_spans(self):
        value = "Текст 🌔" * 5000
        source = "А | Б\n--|--\n**" + value + "** | done\n\nПосле."
        self.assertIsNone(rich_message(source))
        spans = self.checked(source, "А · Б\n• " + value + " · done\n\nПосле.", 97)
        self.assertEqual("".join(s for _, s in spans).replace(" ", ""), "АБ" + value.replace(" ", ""))
        wide = "\n".join("|".join([cell] * 21) for cell in ("Name", "--", "entry"))
        self.assertIsNone(rich_message(wide))
        self.assertEqual(format_parts(wide)[0][0].count("entry"), 21)
        tall = "A|B\n--|--\n" + "1|2\n" * 498
        self.assertEqual(len(rich_message(tall)["blocks"][0]["cells"]), 499)
        self.assertIsNone(rich_message(tall + "3|4"))
        self.assertIsNone(rich_message("> quote\n" + tall))
        self.checked(tall, "A · B\n" + "• 1 · 2\n" * 498)

    def test_stress(self):
        word = "а😀中🏝️" * 1700
        spans = self.checked("**" + word + "**", word)
        self.assertEqual("".join(s for _, s in spans), word)
        self.assertTrue(all(kind == "bold" for kind, _ in spans))
        src = "**😀** " * 402
        self.assertEqual(len(self.checked(src, "😀 " * 402)), 402)
        self.assertEqual(format_parts(""), [])
        self.assertEqual(format_parts("\n  "), [])
        with self.assertRaises(ValueError):
            format_parts("😀", 1)

    def test_dialog_headers_use_native_quote_for_literal_topic(self):
        from relay import ui
        from relay.storage import visible
        topic = '📁 Пример · **тема** [разбор](https://example.org) `код`'
        for phase, label in (("commentary", "💬 Ход работы"), ("final_answer", "✅ Ответ"),
                             ("partial_answer", "✍️ Промежуточный ответ")):
            with self.subTest(phase=phase):
                turn = {"id": "1", "items": [{"type": "agentMessage", "phase": phase, "text": "Проверка **готова**"}]}
                key, raw = next(visible(turn))
                text = ui.dialog_message({"title": "demo · " + topic}, raw)
                spans = self.checked(text, f"{label}\n{topic}\n\nПроверка готова")
                self.assertEqual(spans, [("bold", label), ("blockquote", topic), ("bold", "готова")])
                self.assertEqual(next(visible(turn))[0], key)

    def test_dialog_history_keeps_headings_and_tail(self):
        from relay import ui
        row = {"title": "Тема " + "А" * 140}
        topic = ui.shorten(row["title"], 70)
        first = "**💬 Ход работы**\n\n" + "а" * 8000 + "конец"
        last = "**✅ Ответ**\n\nГотово"
        history = ui.history(row, [first, last])
        self.assertEqual(len(history), 6000)
        rendered = "".join(text for text, _ in format_parts(history))
        self.assertTrue(rendered.startswith("💬 Ход работы\n" + topic + "\n\n…"))
        self.assertTrue(rendered.endswith("конец\n\n✅ Ответ\n" + topic + "\n\nГотово"))
        self.assertEqual(ui.history(row, []), "Ответов пока нет.")


if __name__ == "__main__":
    unittest.main()

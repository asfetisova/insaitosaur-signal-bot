"""Removes personal data from chat messages before they go to the model or to the base.

This is a filter by patterns: it catches phones, e-mails, nicknames, links, addresses and
most Russian names, but cannot promise to catch every one of them.
"""
from __future__ import annotations

import re

EMAIL_RE = re.compile(r"\S+@\S+\.\w+")
PHONE_RE = re.compile(r"(?<!\d)\+?\d(?:[\s().-]*\d){9,13}(?!\d)")       # also INN, passport, cards by parts
NICK_RE = re.compile(r"(?<![\w/])@\w{4,}")
URL_RE = re.compile(r"https?://([^\s/]+)\S*")
ADDRESS_RE = re.compile(r"(?i)\b(?:адрес\w*|прожива\w+|зарегистрирован\w* по)\b[^\n]{0,200}")
CAP = r"[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?"
# «Ивановой Марии Петровны», «Иван Петрович»: up to two words before a patronymic, one after
PATRONYMIC_RE = re.compile(rf"(?:{CAP}[ \u00a0]+){{0,2}}[А-ЯЁ][а-яё]+(?:вич(?:а|у|ем|е)?|(?:вн|ичн)(?:а|ы|е|у|ой))\b(?:[ \u00a0]+{CAP})?")
FIRST_NAMES = """
Александр Алексе Алеш Алёш Леш Андре Антон Артур Анатоли Арсени Артем Артём Борис Вадим Валентин Валери Василис Васили
Виктор Витали Владимир Владислав Влад Вячеслав Слав Геннади Георги Глеб Григори Данил Данила Денис Димитри Дмитри
Дим Евгени Жен Егор Иван Ван Игор Илларион Иль Кирилл Кол Константин Кост Максим Матве Михаил Миш Никит Никола Олег
Павел Павл Паш Петр Пётр Роман Ром Руслан Серге Сереж Серёж Станислав Стас Степан Тимофе Тимур Федор Фёдор
Эдуард Юри Юр Ярослав Александр Саш Алин Алл Ален Алён Анастаси Наст Ангелин Анн Ан Арин Валентин Варвар
Вероник Виктори Вик Галин Дарь Даш Даян Диан Дин Екатерин Кат Елен Лен Елизавет Лиз Жанн Земфир Илюз Инг Инн Ирин Ир Карин
Кристин Ксени Ксюш Ларис Лили Людмил Люд Маргарит Марин Мари Маш Милен Надежд Над Натали Наталь Наташ Нин
Окса Оксан Ольг Ол Полин Светлан Свет Софи Софь Тамар Татьян Тан Ульян Эльвир Юли Юл Ян
""".split()
ENDING = r"(?:а|ы|е|у|о|и|ю|я|ь|й|ой|ей|ою|ею|ем|ом|ём|ев|ия|ии|ию|ия|ий|ие|ья|ьи|ье|ью|ией|ьей|ам|ям|ович|)"
NAME = rf"(?:{'|'.join(sorted(set(FIRST_NAMES), key=len, reverse=True))}){ENDING}"
# capitalised words that look like a name form but are not one
NOT_NAMES = {"Ан", "Ван", "Вик", "Дим", "Жен", "Иль", "Ир", "Кат", "Лен", "Над", "Наст", "Ол", "Ром", "Ромом", "Свет", "Света",
             "Слава", "Тан", "Юл", "Юр", "Ян", "Надо", "Лизу", "Мари", "Жену", "Жене", "Жена", "Жены", "Женой", "Кола"}
SURNAME = rf"{CAP}(?:(?:ов|ев|ёв|ин|ын)(?:а|ой|у|ым|е)?|(?:ск|цк)(?:ий|ая|ой|ого|ому|им|ую)|ко|ук|юк|ич|ых|их|ян)\b"
NAME_RE = re.compile(rf"(?:\b{SURNAME}[ \u00a0]+)?\b{NAME}\b(?:[ \u00a0]+{CAP})?")
HIDDEN = "[имя]"


def author_words(authors) -> set[str]:
    """Cyrillic words of chat members' names: colleagues are mentioned by them in the text."""
    return {w for a in authors for w in re.findall(r"\b[А-ЯЁ][а-яё]{3,}\b", a or "")} - {"Академия"}


def clean(text: str, names: set[str] = frozenset(), limit: int = 1500) -> str:
    text = URL_RE.sub(r"[ссылка \1]", text or "")
    text = PHONE_RE.sub("[номер]", EMAIL_RE.sub("[почта]", text))
    text = ADDRESS_RE.sub("[адрес]", NICK_RE.sub("[ник]", text))
    text = PATRONYMIC_RE.sub(HIDDEN, text)
    text = NAME_RE.sub(lambda m: m.group(0) if m.group(0) in NOT_NAMES else HIDDEN, text)
    if names:
        text = re.sub(rf"\b(?:{'|'.join(map(re.escape, sorted(names, key=len, reverse=True)))})\b", HIDDEN, text)
    return " ".join(text.split())[:limit]

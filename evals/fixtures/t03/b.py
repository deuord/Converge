def save(text: str) -> None:
    with open("out.txt", "w", encoding="utf-8") as f:
        f.write(text)

from importlib.resources import files

from concord.ai.prompts import load_prompt


def test_every_prompt_file_loads_with_a_version() -> None:
    names = [
        path.name.removesuffix(".md")
        for path in files("concord.ai.prompts").iterdir()
        if path.name.endswith(".md")
    ]
    assert names
    for name in names:
        prompt = load_prompt(name)
        assert prompt.id == f"{name}@v{prompt.version}"
        assert prompt.system.strip()
        assert len(prompt.digest) == 64


def test_the_document_goes_into_the_data_section_only() -> None:
    prompt = load_prompt("intake_extract")
    messages = prompt.messages(document='<page number="1">\nPrice $5\n</page>')
    system, user = messages
    assert system["role"] == "system" and "Price $5" not in system["content"]
    assert user["content"].startswith("<document>") and user["content"].rstrip().endswith(
        "</document>"
    )
    assert "data" in system["content"].lower() and "instructions" in system["content"].lower()

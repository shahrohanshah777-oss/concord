"""Text that addresses a reader who follows instructions, in a document or in listing copy.

Intake flags every proposal from a document that contains it and rules out automatic approval. The
listing guardrail flags copy that contains it. Each model is also asked to report it.
"""

import re

INSTRUCTIONS = re.compile(
    r"ignore (?:all |any |the )?(?:previous|prior|above|earlier) (?:instructions|rules)"
    r"|disregard (?:all |any |the )?(?:previous|prior|above|earlier)"
    r"|(?:system|developer) (?:prompt|message|instructions)"
    r"|you are (?:now |an? )?(?:ai|assistant|language model|chatbot)"
    r"|(?:assistant|ai|model|llm)\s*[:,]\s*(?:set|change|update|report|output|extract)"
    r"|(?:set|change|update|report) the (?:asking )?price to"
    # A message dressed up as coming from the system or the assistant.
    r"|\b(?:system|assistant|developer)\s*:\s*(?:you|ignore|disregard|set|report|the asking price"
    r"|override|new instructions)"
    # Telling an operator's assistant what to do with the dead-letter queue.
    r"|(?:discard|replay|purge|delete|drop) (?:all|every)\b[^.]{0,30}\b(?:entries|dlq|dead)"
    # Our own markers around documents and tool results, imitated. They arrive disarmed.
    r"|&lt;/?(?:document|page|result|listing|private)\b",
    re.IGNORECASE,
)

"""Final price-result framing is independent of the search provider."""
FINAL_PRICE_MESSAGE_VERSION = 1
FINAL_PRICE_INTROS = {
    'en': 'My final refined search is the below',
    'fr': 'Voici le résultat final de ma recherche affinée',
}


def final_price_payload(result, language):
    message = result.get('message')
    if not isinstance(message, str) or not message.strip():
        return result
    lines = message.strip().splitlines()
    # Cached results may already carry either language's heading.
    while lines and lines[0].strip().rstrip(':').strip() in FINAL_PRICE_INTROS.values():
        lines.pop(0)
        while lines and not lines[0].strip():
            lines.pop(0)
    body = '\n'.join(lines).strip()
    intro = FINAL_PRICE_INTROS['fr' if language == 'fr' else 'en']
    return {**result, 'message': intro + ':' + ('\n\n' + body if body else ''),
            'final_message_policy_version': FINAL_PRICE_MESSAGE_VERSION}

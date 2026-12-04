"""Ask Kimi for local retailer targets before looking up actual product offers."""
import json
import logging
import re
from unicodedata import combining, normalize

from agent import AgentError, call_hoplite_agent

logger = logging.getLogger(__name__)
MAX_RETAILERS = 8


def retailer_key(value):
    folded = normalize('NFKD', value.casefold())
    return ' '.join(re.findall(r'[^\W_]+', ''.join(c for c in folded if not combining(c))))


def retailer_label(value):
    if not isinstance(value, str):
        return None
    # Labels become quoted query terms; reject URLs, newlines and query syntax.
    value = value.strip()
    if not re.fullmatch(r"[^\W_][\w .&'’()+-]{0,79}", value):
        return None
    return value


def parse_retailers(response):
    if not isinstance(response, dict):
        return []
    raw = response.get('retailers')
    # Support agents which keep their established message-string envelope.
    if raw is None and isinstance(response.get('message'), str):
        try:
            nested = json.loads(response['message'])
            raw = nested.get('retailers') if isinstance(nested, dict) else nested
        except (ValueError, TypeError):
            return []
    if not isinstance(raw, list):
        return []
    retailers = []
    for row in raw[:32]:
        name = retailer_label(row if isinstance(row, str) else row.get('name') if isinstance(row, dict) else None)
        if not name or retailer_key(name).split()[0] == 'amazon':
            continue
        aliases = row.get('aliases', []) if isinstance(row, dict) else []
        aliases = aliases if isinstance(aliases, list) else []
        aliases = [label for item in aliases[:10] if (label := retailer_label(item))
                   and retailer_key(label).split()[0] != 'amazon']
        keys = {retailer_key(label) for label in [name, *aliases]}
        existing = next((r for r in retailers if keys & {
            retailer_key(label) for label in [r['name'], *r['aliases']]
        }), None)
        if existing is not None:
            existing['aliases'] = list(dict.fromkeys([*existing['aliases'], name, *aliases]))[:10]
            continue
        retailers.append({'name': name, 'aliases': list(dict.fromkeys(aliases))[:10]})
        if len(retailers) == MAX_RETAILERS:
            break
    return retailers


def discover_retailers(city, country, language, *, postal_code=None, fallback=()):
    """Retailer names guide discovery; only subsequent search results supply offers."""
    try:
        response = call_hoplite_agent({
            'task': 'retailer_discovery', 'city': city, 'country': country,
            'postal_code': postal_code, 'language': language,
            'category': 'liquid laundry detergent', 'max_retailers': MAX_RETAILERS,
        }, pilot_mode=True)
        retailers = parse_retailers(response)
    except AgentError as exc:
        logger.warning('Kimi retailer discovery unavailable for country %s (%s)', country, type(exc).__name__)
        retailers = []
    if retailers:
        source = 'kimi'
    else:
        source = 'fallback'
        retailers = [{'name': name, 'aliases': []} for name in fallback][:MAX_RETAILERS]
        logger.warning('Using fallback retailer targets for country %s', country)
    return {'source': source, 'city': city, 'country': country,
            'postal_code': postal_code, 'retailers': retailers}

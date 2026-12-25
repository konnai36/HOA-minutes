"""ECB reference exchange rate for the presentation currency."""
from datetime import date
from urllib.error import URLError
from urllib.request import urlopen
from xml.etree import ElementTree

SOURCE = 'https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml'
SOURCE_PAGE = 'https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates/html/index.en.html'


def parse_rate(xml):
    namespace = '{http://www.ecb.int/vocabulary/2002-08-01/eurofxref}'
    root = ElementTree.fromstring(xml)
    quotes = root.find(f'{namespace}Cube/{namespace}Cube')
    if quotes is None:
        raise ValueError('Missing ECB quotes')
    rate_date = date.fromisoformat(quotes.attrib['time'])
    rates = {entry.attrib['currency']: float(entry.attrib['rate']) for entry in quotes}
    rate = rates['JPY'] / rates['USD']
    if not 0 < rate < 100000:
        raise ValueError('Invalid exchange rate')
    return format(rate, '.6f'), rate_date.isoformat()


def fetch_rate():
    try:
        with urlopen(SOURCE, timeout=5) as response:
            return parse_rate(response.read(65536))
    except (URLError, OSError, KeyError, ValueError, ZeroDivisionError, ElementTree.ParseError):
        return None


def effective_rate(config):
    if config.get('fx_mode', 'auto') == 'auto' and config.get('ecb_rate'):
        return float(config['ecb_rate'])
    return float(config['yen_per_usd'])

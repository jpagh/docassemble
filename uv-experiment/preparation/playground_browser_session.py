"""Proof-only sign-in form replay and same-origin redirect evidence."""
from html.parser import HTMLParser
import urllib.parse
import urllib.request


def same_origin(base, value):
    destination = urllib.parse.urlsplit(urllib.parse.urljoin(base, value))
    origin = urllib.parse.urlsplit(base)
    assert (destination.scheme, destination.hostname, destination.port or 80) == (
        origin.scheme, origin.hostname, origin.port or 80), 'browser redirect crossed origin'
    assert not destination.username and not destination.password and not destination.fragment
    return urllib.parse.urlunsplit(destination)


class SignInFields(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.fields = {}

    def handle_starttag(self, tag, attributes):
        attributes = dict(attributes)
        if tag == 'input' and attributes.get('name') in ('csrf_token', 'next', 'reg_next'):
            name = attributes['name']
            assert name not in self.fields, 'duplicate browser sign-in field'
            self.fields[name] = attributes.get('value', '')


def sign_in_form(html, base):
    parser = SignInFields()
    parser.feed(html)
    fields = parser.fields
    assert fields.get('csrf_token') and fields.get('next'), 'browser sign-in fields missing'
    for name in ('next', 'reg_next'):
        if fields.get(name):
            same_origin(base + '/user/sign-in', fields[name])
    return dict(fields, email='admin@example.com', password='FixtureAdmin101!', submit='Sign in')


class BrowserRedirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, base):
        super().__init__()
        self.base = base
        self.hops = []

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        destination = same_origin(self.base, newurl)
        following = super().redirect_request(req, fp, code, msg, headers, destination)
        assert following is not None
        self.hops.append({'path': urllib.parse.urlsplit(req.full_url).path,
                          'method': req.get_method(), 'status': code,
                          'next_method': following.get_method()})
        return following


def authenticate_browser(request, base):
    code, html = request('/user/sign-in?next=/package_preview')
    assert code == 200
    code, _ = request('/user/sign-in', sign_in_form(html, base), form=True)
    assert code == 200, 'browser sign-in terminal request refused'
    code, html = request('/package_preview')
    assert code == 200 and request.last_response['terminal']['path'] == '/package_preview', 'browser authentication missing'
    assert '<h1>Managed package changes</h1>' in html and 'id="upgrade"' in html, 'browser administrator authority missing'

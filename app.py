# Test 1: Syntax check
compile(open('app.py').read(), 'app.py', 'exec')
print("✅ Syntax check passed")

# Test 2: Import test
from app import app
print("✅ Import test passed")

# Test 3: Routes available
with app.test_client() as c:
    routes = [rule.rule for rule in app.url_map.iter_rules()]
    expected = ['/', '/health', '/config', '/report', '/setup', '/api/link', '/api/dashboard', '/api/members', '/api/meta/retry', '/api/pageview', '/telegram/webhook']
    for route in expected:
        assert route in routes, f"Missing route: {route}"
    print("✅ All routes available")

# Test 5: Health endpoint
with app.test_client() as c:
    r = c.get('/health')
    assert r.status_code == 200
    data = r.get_json()
    assert data['status'] == 'ok'
    print("✅ Health endpoint test passed")

# Test 6: Config page
with app.test_client() as c:
    r = c.get('/config')
    assert r.status_code == 200
    print("✅ Config page test passed")

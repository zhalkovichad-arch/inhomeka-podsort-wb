"""Шифрует data.json паролем и вставляет в страницу.
Запуск: DASH_PASSWORD=... python3 encrypt.py data.json web/template.html out/index.html
"""
import base64, gzip, json, os, sys
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes

src, tpl, out = sys.argv[1:4]
pw = os.environ['DASH_PASSWORD']
it = 310000
salt, iv = os.urandom(16), os.urandom(12)
key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=it).derive(pw.encode())
data = AESGCM(key).encrypt(iv, gzip.compress(open(src, 'rb').read(), 9), None)
b = lambda x: base64.b64encode(x).decode()
payload = json.dumps({'salt': b(salt), 'iv': b(iv), 'iter': it, 'data': b(data)})
os.makedirs(os.path.dirname(out) or '.', exist_ok=True)
open(out, 'w', encoding='utf-8').write(open(tpl, encoding='utf-8').read().replace('__PAYLOAD__', payload))
print('written', out, os.path.getsize(out))

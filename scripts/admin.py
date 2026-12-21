from getpass import getpass

from app.auth import Credentials, create, hasher
from app.core import db

if __name__ == "__main__":
    b = Credentials(email=input("Email "), password=getpass())
    with db.begin() as c:
        print(create(c, "ADMIN", b.email.lower(), hasher.hash(b.password)))

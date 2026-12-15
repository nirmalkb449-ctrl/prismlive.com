import sqlite3
import os

for db_path in ['instance/prismlive.db', 'prismlive.db']:
    if os.path.exists(db_path):
        db = sqlite3.connect(db_path)
        db.execute("DELETE FROM users WHERE email='nirmalkb449@gmail.com'")
        db.commit()
        print('Deleted from', db_path)
        db.close()
print('Done')
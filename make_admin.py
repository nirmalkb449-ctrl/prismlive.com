import sqlite3

# Connect to the real database
conn = sqlite3.connect('prismlive.db')
cursor = conn.cursor()

# Update user role to superadmin
cursor.execute("UPDATE users SET role='superadmin' WHERE email='nirmalkb449@gmail.com'")
conn.commit()

# Verify the update
cursor.execute("SELECT first_name, email, role FROM users WHERE email='nirmalkb449@gmail.com'")
print(cursor.fetchone())

conn.close()
print("Done! You are now superadmin")
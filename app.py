from dotenv import load_dotenv
load_dotenv(override=True)

import re
from datetime import date
import pandas as pd
import plotly.express as px
import streamlit as st
import mysql.connector

from db import (
    fetch_all, fetch_one, execute, transaction,
    friendly_db_error, hash_password, verify_password
)

st.set_page_config(
    page_title="RetailFlow | Inventory & Sales",
    page_icon="🛍️",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700&family=Manrope:wght@500;600;700;800&display=swap');

html, body, [class*="css"] {
    font-family: 'DM Sans', sans-serif;
}

.stApp {
    background: #f5f7fb;
}

[data-testid="stSidebar"] {
    background: linear-gradient(180deg,#111827,#18243a);
}

[data-testid="stSidebar"] * {
    color: #eef2ff !important;
}

h1, h2, h3 {
    font-family: 'Manrope', sans-serif;
    color: #172033;
}

.hero {
    padding: 28px 30px;
    border-radius: 20px;
    color: white;
    background: linear-gradient(120deg,#172554,#2563eb 58%,#0ea5e9);
}

.hero h1 {
    color: white;
    font-size: 2.15rem;
}

.hero p {
    color: #dbeafe;
}

.kpi {
    background: white;
    padding: 18px 20px;
    border: 1px solid #e8edf5;
    border-radius: 16px;
    min-height: 112px;
}

.kpi-label {
    color: #667085;
    font-size: .83rem;
    font-weight: 600;
}

.kpi-value {
    color: #101828;
    font-size: 1.65rem;
    font-weight: 800;
    margin-top: 8px;
}

.kpi-icon {
    float: right;
    font-size: 1.3rem;
}

.panel {
    background: white;
    border: 1px solid #e8edf5;
    border-radius: 16px;
    padding: 18px 20px;
}

div.stButton > button {
    border-radius: 10px;
    font-weight: 600;
}

/* Sidebar workspace spacing */
[data-testid="stSidebar"] [data-testid="stRadio"] [role="radiogroup"] {
    display: flex;
    flex-direction: column;
    gap: 12px;
}

[data-testid="stSidebar"] [data-testid="stRadio"] [role="radiogroup"] > label {
    margin: 0 !important;
    padding: 12px 14px !important;
    border-radius: 10px !important;
    min-height: 42px;
}

</style>
""", unsafe_allow_html=True)


def money(value):
    return f"₹{float(value or 0):,.2f}"


def show_error(exc):
    st.error(friendly_db_error(exc))


def safe_df(rows):
    return pd.DataFrame(rows) if rows else pd.DataFrame()


# ---------------- DELETE (BACKEND) ----------------

def col(row, name, index=0):
    # works with both dictionary and tuple cursors
    return row[name] if isinstance(row, dict) else row[index]


def delete_purchase(purchase_id):
    """Delete a purchase and take its quantities back out of stock."""
    with transaction() as (_, cur):

        cur.execute(
            "SELECT Product_ID,Quantity FROM Purchase_Item "
            "WHERE Purchase_ID=%s",
            (purchase_id,)
        )
        items = [
            (col(r, "Product_ID", 0), col(r, "Quantity", 1))
            for r in cur.fetchall()
        ]

        # Check every product before changing anything
        expected = {}
        for pid, qty in items:
            cur.execute(
                "SELECT Stock FROM Product WHERE Product_ID=%s FOR UPDATE",
                (pid,)
            )
            stock = col(cur.fetchone(), "Stock")
            expected[pid] = expected.get(pid, stock) - qty

            if expected[pid] < 0:
                raise ValueError(
                    "Cannot delete: some of this stock is already used "
                    f"(product ID {pid})."
                )

        cur.execute(
            "DELETE FROM Purchase_Item WHERE Purchase_ID=%s",
            (purchase_id,)
        )
        cur.execute(
            "DELETE FROM Purchase WHERE Purchase_ID=%s",
            (purchase_id,)
        )

        # Set the final value, so a database trigger cannot subtract twice
        for pid, stock in expected.items():
            cur.execute(
                "UPDATE Product SET Stock=%s WHERE Product_ID=%s",
                (stock, pid)
            )


def delete_order(order_id):
    """Delete a cancelled order. Stock is not changed here."""
    with transaction() as (_, cur):

        cur.execute(
            "SELECT Status FROM Orders WHERE Order_ID=%s FOR UPDATE",
            (order_id,)
        )
        row = cur.fetchone()

        if not row or col(row, "Status") != "Cancelled":
            raise ValueError("Only cancelled orders can be deleted.")

        cur.execute("DELETE FROM Order_Item WHERE Order_ID=%s", (order_id,))
        cur.execute("DELETE FROM Orders WHERE Order_ID=%s", (order_id,))


def delete_customer(customer_id):
    """Delete a customer with no orders, including their login."""
    with transaction() as (_, cur):

        cur.execute(
            "SELECT COUNT(*) AS n FROM Orders WHERE Customer_ID=%s",
            (customer_id,)
        )
        if col(cur.fetchone(), "n"):
            raise ValueError(
                "This customer has orders. In Orders & sales, cancel and "
                "delete them first. Completed orders are kept."
            )

        cur.execute(
            "DELETE FROM Users WHERE Customer_ID=%s AND Role='customer'",
            (customer_id,)
        )
        cur.execute(
            "DELETE FROM Customer_Email WHERE Customer_ID=%s",
            (customer_id,)
        )
        cur.execute(
            "DELETE FROM Customer WHERE Customer_ID=%s",
            (customer_id,)
        )


def delete_section(title, items, label, id_field, action, key):
    """Frontend: dropdown, confirm checkbox and delete button."""
    st.divider()
    st.markdown(f"### Delete {title}")

    if not items:
        st.info(f"No {title} available to delete.")
        return

    selected = st.selectbox(
        f"Choose {title}", items, format_func=label, key=f"{key}_select"
    )
    record_id = selected[id_field]

    sure = st.checkbox(
        "I understand this cannot be undone", key=f"{key}_sure_{record_id}"
    )

    if st.button(f"Delete {title}", disabled=not sure, key=f"{key}_button"):
        try:
            action(record_id)
            st.success(f"Deleted {title} #{record_id}.")
            st.rerun()

        except ValueError as exc:
            st.warning(str(exc))

        except mysql.connector.Error as exc:
            show_error(exc)


# ---------------- LOGIN ----------------

def login_user(email, password):
    row = fetch_one(
        """
        SELECT User_ID, Email, Password_Hash, Role, Customer_ID
        FROM Users
        WHERE Email=%s
        """,
        (email.strip().lower(),)
    )

    if row and verify_password(password, row["Password_Hash"]):
        st.session_state.user = {
            "user_id": row["User_ID"],
            "username": row["Email"],
            "role": row["Role"],
            "customer_id": row["Customer_ID"]
        }
        return True

    return False


def register_customer(email, password, phone, birth_date,
                      street, city, pin):

    email = email.strip().lower()

    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ValueError("Enter a valid email address.")

    if len(password) < 8:
        raise ValueError("Password must contain at least 8 characters.")

    if not re.fullmatch(r"[0-9+ -]{7,15}", phone):
        raise ValueError("Enter a valid phone number.")

    if not re.fullmatch(r"\d{6}", pin):
        raise ValueError("PIN must contain exactly 6 digits.")

    with transaction() as (_, cur):

        cur.execute(
            """
            INSERT INTO Customer
            (Phone, Birth_Date, Street, City, PIN)
            VALUES (%s,%s,%s,%s,%s)
            """,
            (phone, birth_date, street or None, city or None, pin)
        )

        customer_id = cur.lastrowid

        cur.execute(
            """
            INSERT INTO Customer_Email (Customer_ID, Email)
            VALUES (%s,%s)
            """,
            (customer_id, email)
        )

        cur.execute(
            """
            INSERT INTO Users
            (Email, Password_Hash, Role, Customer_ID)
            VALUES (%s,%s,'customer',%s)
            """,
            (email, hash_password(password), customer_id)
        )


def login_page():

    st.markdown("""
    <div class="hero">
      <div style="font-size:.78rem;font-weight:700;letter-spacing:2px;color:#bfdbfe">
        RETAILFLOW • SMART STORE OPERATIONS
      </div>
      <h1>Everything in your store, in one place.</h1>
      <p>Manage stock, suppliers, customer orders and sales.</p>
    </div>
    """, unsafe_allow_html=True)

    st.write("")

    left, right = st.columns([1.15, .85], gap="large")

    with left:
        st.subheader("A clearer view of your retail business")

        c1, c2, c3 = st.columns(3)

        for col, icon, title, desc in [
            (c1, "📦", "Inventory", "Live stock visibility"),
            (c2, "🧾", "Orders", "Track every order"),
            (c3, "📈", "Insights", "Sales and stock reports"),
        ]:
            with col:
                st.markdown(
                    f'<div class="kpi"><div>{icon}</div>'
                    f'<b>{title}</b><p>{desc}</p></div>',
                    unsafe_allow_html=True
                )

        products = fetch_all(
            "SELECT Name,Category,Price,Stock FROM Product "
            "ORDER BY Product_ID DESC LIMIT 4"
        )

        st.markdown("#### Featured products")

        if products:
            cols = st.columns(min(4, len(products)))

            for col, p in zip(cols, products):
                with col:
                    st.markdown(
                        f'<div class="panel"><b>{p["Name"]}</b>'
                        f'<p>{p["Category"] or "General"}</p>'
                        f'<h3>{money(p["Price"])}</h3>'
                        f'<p>{p["Stock"]} in stock</p></div>',
                        unsafe_allow_html=True
                    )

    with right:
        tab_login, tab_register = st.tabs(
            ["Sign in", "Create customer account"]
        )

        with tab_login:

            st.subheader("Welcome back")

            with st.form("login_form"):

                email = st.text_input("Email address")
                password = st.text_input(
                    "Password", type="password"
                )

                submitted = st.form_submit_button(
                    "Sign in", use_container_width=True
                )

            if submitted:
                try:
                    if login_user(email, password):
                        st.rerun()
                    else:
                        st.error("Invalid email or password.")

                except mysql.connector.Error as exc:
                    show_error(exc)

        with tab_register:

            st.subheader("Join the store")

            with st.form("register_form"):

                r_email = st.text_input("Email address")
                r_password = st.text_input(
                    "Password (minimum 8 characters)",
                    type="password"
                )
                r_phone = st.text_input("Phone")
                r_birth = st.date_input(
                    "Birth date",
                    value=date(2000, 1, 1),
                    max_value=date.today()
                )
                r_street = st.text_input("Street")
                r_city = st.text_input(
                    "City", value="Bengaluru"
                )
                r_pin = st.text_input(
                    "PIN (6 digits)", max_chars=6
                )

                registered = st.form_submit_button(
                    "Create account", use_container_width=True
                )

            if registered:
                try:
                    register_customer(
                        r_email, r_password, r_phone,
                        r_birth, r_street, r_city, r_pin
                    )
                    st.success(
                        "Account created. Sign in with your email."
                    )

                except ValueError as exc:
                    st.warning(str(exc))

                except mysql.connector.Error as exc:
                    show_error(exc)


# ---------------- DASHBOARD ----------------

def kpi_card(col, label, value, icon):

    col.markdown(
        f'<div class="kpi">'
        f'<span class="kpi-icon">{icon}</span>'
        f'<div class="kpi-label">{label}</div>'
        f'<div class="kpi-value">{value}</div>'
        f'</div>',
        unsafe_allow_html=True
    )


def admin_overview():

    st.title("Inventory dashboard")
    st.caption(
        "Monitor stock, purchases, orders, and sales in one place."
    )

    metrics = fetch_one("""
        SELECT
          (SELECT COUNT(*) FROM Product) products,
          (SELECT COUNT(*) FROM Supplier) suppliers,
          (SELECT COUNT(*) FROM Customer) customers,
          (SELECT COUNT(*) FROM Purchase) purchases,
          (SELECT COUNT(*) FROM Orders) orders,
          (SELECT COUNT(*) FROM Sale) sales,
          (SELECT COALESCE(SUM(Stock),0) FROM Product) units,
          (SELECT COALESCE(SUM(Total_Amount),0) FROM Sale) revenue
    """)

    cols = st.columns(4)

    vals = [
        ("Total products", metrics["products"], "📦"),
        ("Total suppliers", metrics["suppliers"], "🚚"),
        ("Total customers", metrics["customers"], "👥"),
        ("Total purchases", metrics["purchases"], "🧾"),
        ("Total orders", metrics["orders"], "🛒"),
        ("Total sales", metrics["sales"], "💰"),
        ("Inventory stock", f'{metrics["units"]:,}', "🏷️"),
        ("Sales revenue", money(metrics["revenue"]), "₹"),
    ]

    for i, (label, value, icon) in enumerate(vals):
        kpi_card(cols[i % 4], label, value, icon)

    st.write("")

    left, right = st.columns(2)

    with left:
        st.markdown("### Sales overview")

        sales = fetch_all("""
            SELECT DATE_FORMAT(Sale_Date,'%Y-%m') AS Month,
                   SUM(Total_Amount) AS Revenue
            FROM Sale
            GROUP BY DATE_FORMAT(Sale_Date,'%Y-%m')
            ORDER BY Month
        """)

        if sales:
            st.plotly_chart(
                px.line(
                    pd.DataFrame(sales),
                    x="Month", y="Revenue", markers=True
                ),
                use_container_width=True
            )
        else:
            st.info("No sales data available yet.")

    with right:
        st.markdown("### Purchase overview")

        purchases = fetch_all("""
            SELECT DATE_FORMAT(p.Purchase_Date,'%Y-%m') AS Month,
                   SUM(pi.Quantity*pi.Unit_Cost) AS Amount
            FROM Purchase p
            JOIN Purchase_Item pi
              ON pi.Purchase_ID=p.Purchase_ID
            GROUP BY DATE_FORMAT(p.Purchase_Date,'%Y-%m')
            ORDER BY Month
        """)

        if purchases:
            st.plotly_chart(
                px.bar(
                    pd.DataFrame(purchases),
                    x="Month", y="Amount"
                ),
                use_container_width=True
            )
        else:
            st.info("No purchase data available yet.")

    st.markdown("### Low-stock alerts")

    threshold = st.number_input(
        "Alert when stock is at or below",
        min_value=0, max_value=100, value=10
    )

    low_rows = fetch_all(
        """
        SELECT Product_ID,Name,Category,Stock
        FROM Product
        WHERE Stock<=%s
        ORDER BY Stock
        """,
        (threshold,)
    )

    if low_rows:
        st.dataframe(
            safe_df(low_rows),
            use_container_width=True,
            hide_index=True
        )
    else:
        st.success("No products at the selected threshold.")

    st.markdown("### Recent orders")

    rows = fetch_all("""
        SELECT o.Order_ID,o.Order_Date,o.Status,c.Phone,
               COALESCE(SUM(oi.Quantity*p.Price),0) AS Order_Total
        FROM Orders o
        JOIN Customer c ON c.Customer_ID=o.Customer_ID
        LEFT JOIN Order_Item oi ON oi.Order_ID=o.Order_ID
        LEFT JOIN Product p ON p.Product_ID=oi.Product_ID
        GROUP BY o.Order_ID,o.Order_Date,o.Status,c.Phone
        ORDER BY o.Order_ID DESC LIMIT 8
    """)

    st.dataframe(
        safe_df(rows),
        use_container_width=True,
        hide_index=True
    )


# ---------------- SUPPLIERS ----------------

def suppliers_page():

    st.title("Supplier management")

    a, b = st.columns([.9, 1.1])

    with a:

        st.markdown("### Add supplier")

        with st.form("supplier_add"):

            name = st.text_input("Supplier name")
            phone = st.text_input("Phone")
            emails = st.text_area(
                "Email addresses (one per line)"
            )

            add = st.form_submit_button("Add supplier")

        if add:
            try:
                with transaction() as (_, cur):

                    cur.execute(
                        "INSERT INTO Supplier (Name,Phone) "
                        "VALUES (%s,%s)",
                        (name.strip(), phone.strip())
                    )

                    sid = cur.lastrowid

                    for email in sorted({
                        x.strip().lower()
                        for x in emails.splitlines() if x.strip()
                    }):
                        cur.execute(
                            "INSERT INTO Supplier_Email "
                            "(Supplier_ID,Email) VALUES (%s,%s)",
                            (sid, email)
                        )

                st.success("Supplier added.")
                st.rerun()

            except mysql.connector.Error as exc:
                show_error(exc)

    with b:

        st.markdown("### Supplier directory")

        rows = fetch_all("""
            SELECT s.Supplier_ID,s.Name,s.Phone,
                   GROUP_CONCAT(se.Email SEPARATOR ', ') AS Emails
            FROM Supplier s
            LEFT JOIN Supplier_Email se
              ON se.Supplier_ID=s.Supplier_ID
            GROUP BY s.Supplier_ID,s.Name,s.Phone
            ORDER BY s.Supplier_ID DESC
        """)

        st.dataframe(
            safe_df(rows),
            use_container_width=True,
            hide_index=True
        )

    st.divider()
    st.markdown("### Edit or delete")

    suppliers = fetch_all(
        "SELECT Supplier_ID,Name,Phone FROM Supplier ORDER BY Name"
    )

    if suppliers:

        selected = st.selectbox(
            "Choose supplier",
            suppliers,
            format_func=lambda x:
                f'{x["Supplier_ID"]} · {x["Name"]}'
        )

        current_emails = fetch_all(
            "SELECT Email FROM Supplier_Email WHERE Supplier_ID=%s",
            (selected["Supplier_ID"],)
        )

        with st.form("supplier_edit"):

            ename = st.text_input(
                "Name", value=selected["Name"]
            )

            ephone = st.text_input(
                "Phone", value=selected["Phone"]
            )

            eemails = st.text_area(
                "Emails (one per line)",
                value="\n".join(
                    x["Email"] for x in current_emails
                )
            )

            c1, c2 = st.columns(2)

            save = c1.form_submit_button("Save changes")
            delete = c2.form_submit_button("Delete supplier")

        if save:
            try:
                with transaction() as (_, cur):

                    cur.execute(
                        "UPDATE Supplier SET Name=%s,Phone=%s "
                        "WHERE Supplier_ID=%s",
                        (
                            ename.strip(),
                            ephone.strip(),
                            selected["Supplier_ID"]
                        )
                    )

                    cur.execute(
                        "DELETE FROM Supplier_Email "
                        "WHERE Supplier_ID=%s",
                        (selected["Supplier_ID"],)
                    )

                    for email in sorted({
                        x.strip().lower()
                        for x in eemails.splitlines() if x.strip()
                    }):
                        cur.execute(
                            "INSERT INTO Supplier_Email "
                            "(Supplier_ID,Email) VALUES (%s,%s)",
                            (selected["Supplier_ID"], email)
                        )

                st.success("Supplier updated.")
                st.rerun()

            except mysql.connector.Error as exc:
                show_error(exc)

        if delete:
            try:
                sid = selected["Supplier_ID"]

                with transaction() as (_, cur):
                    cur.execute(
                        "DELETE FROM Supplier_Email WHERE Supplier_ID=%s",
                        (sid,)
                    )
                    cur.execute(
                        "DELETE FROM Supplier WHERE Supplier_ID=%s",
                        (sid,)
                    )

                st.success("Supplier deleted.")
                st.rerun()

            except mysql.connector.Error as exc:
                show_error(exc)
    else:
        st.info("Add a supplier to get started.")


# ---------------- PRODUCTS ----------------

def products_page():

    st.title("Products & inventory")

    with st.expander("＋ Add a product"):

        with st.form("product_add"):

            c1, c2, c3, c4 = st.columns(4)

            name = c1.text_input("Product name")
            category = c2.text_input("Category")
            price = c3.number_input(
                "Selling price (₹)",
                min_value=.01, value=10.0
            )
            stock = c4.number_input(
                "Opening stock",
                min_value=0, value=0
            )

            add = st.form_submit_button("Create product")

        if add:
            try:
                execute(
                    """
                    INSERT INTO Product (Name,Category,Price,Stock)
                    VALUES (%s,%s,%s,%s)
                    """,
                    (
                        name.strip(),
                        category.strip() or None,
                        price,
                        stock
                    )
                )

                st.success("Product created.")
                st.rerun()

            except mysql.connector.Error as exc:
                show_error(exc)

    f1, f2 = st.columns(2)

    search = f1.text_input("Search products")

    categories = fetch_all(
        "SELECT DISTINCT Category FROM Product "
        "WHERE Category IS NOT NULL ORDER BY Category"
    )

    category_options = ["All categories"] + [
        x["Category"] for x in categories
    ]

    category_filter = f2.selectbox(
        "Category", category_options
    )

    sql = """
        SELECT Product_ID,Name,Category,Price,Stock
        FROM Product WHERE Name LIKE %s
    """

    params = [f"%{search}%"]

    if category_filter != "All categories":
        sql += " AND Category=%s"
        params.append(category_filter)

    sql += " ORDER BY Name"

    rows = fetch_all(sql, tuple(params))

    st.dataframe(
        safe_df(rows),
        use_container_width=True,
        hide_index=True
    )

    st.caption(f"{len(rows)} product(s)")

    st.divider()
    st.markdown("### Update or remove product")

    if rows:

        product = st.selectbox(
            "Select product",
            rows,
            format_func=lambda x:
                f'{x["Product_ID"]} · {x["Name"]}'
        )

        with st.form("product_edit"):

            c1, c2, c3 = st.columns(3)

            pname = c1.text_input(
                "Name", value=product["Name"]
            )

            pcat = c2.text_input(
                "Category", value=product["Category"] or ""
            )

            pprice = c3.number_input(
                "Price (₹)",
                min_value=.01,
                value=float(product["Price"])
            )

            pstock = st.number_input(
                "Set stock",
                min_value=0,
                value=int(product["Stock"])
            )

            c1, c2 = st.columns(2)

            save = c1.form_submit_button("Save product")
            delete = c2.form_submit_button("Delete product")

        if save:
            try:
                execute(
                    """
                    UPDATE Product
                    SET Name=%s,Category=%s,Price=%s,Stock=%s
                    WHERE Product_ID=%s
                    """,
                    (
                        pname.strip(),
                        pcat.strip() or None,
                        pprice,
                        pstock,
                        product["Product_ID"]
                    )
                )

                st.success("Product updated.")
                st.rerun()

            except mysql.connector.Error as exc:
                show_error(exc)

        if delete:
            try:
                execute(
                    "DELETE FROM Product WHERE Product_ID=%s",
                    (product["Product_ID"],)
                )

                st.success("Product deleted.")
                st.rerun()

            except mysql.connector.Error as exc:
                show_error(exc)


# ---------------- PURCHASES ----------------

def purchases_page():

    st.title("Purchases · Stock in")

    suppliers = fetch_all(
        "SELECT Supplier_ID,Name FROM Supplier ORDER BY Name"
    )

    products = fetch_all(
        "SELECT Product_ID,Name,Stock FROM Product ORDER BY Name"
    )

    if not suppliers or not products:
        st.warning(
            "Create at least one supplier and one product first."
        )
        return

    with st.form("purchase_form"):

        supplier = st.selectbox(
            "Supplier",
            suppliers,
            format_func=lambda x: x["Name"]
        )

        pdate = st.date_input(
            "Purchase date", value=date.today()
        )

        st.markdown("#### Purchase line items")

        options = {
            f'{p["Name"]} · current stock {p["Stock"]}':
            p["Product_ID"] for p in products
        }

        lines = []

        for i in range(min(6, len(products))):

            c1, c2, c3 = st.columns([2, 1, 1])

            label = c1.selectbox(
                f"Product {i+1}",
                ["— skip —"] + list(options),
                key=f"purchase_product_{i}"
            )

            qty = c2.number_input(
                "Quantity",
                min_value=1,
                value=1,
                key=f"purchase_qty_{i}"
            )

            cost = c3.number_input(
                "Unit cost ₹",
                min_value=.01,
                value=1.0,
                key=f"purchase_cost_{i}"
            )

            if label != "— skip —":
                lines.append(
                    (options[label], int(qty), float(cost))
                )

        submit = st.form_submit_button(
            "Record purchase & increase stock"
        )

    if submit:

        if not lines:
            st.warning("Select at least one product.")
            return

        if len({x[0] for x in lines}) != len(lines):
            st.warning(
                "Choose each product only once in a purchase."
            )
            return

        try:
            with transaction() as (_, cur):

                cur.execute(
                    """
                    INSERT INTO Purchase (Purchase_Date,Supplier_ID)
                    VALUES (%s,%s)
                    """,
                    (pdate, supplier["Supplier_ID"])
                )

                purchase_id = cur.lastrowid

                for pid, qty, cost in lines:

                    cur.execute(
                        """
                        INSERT INTO Purchase_Item
                        (Purchase_ID,Product_ID,Quantity,Unit_Cost)
                        VALUES (%s,%s,%s,%s)
                        """,
                        (purchase_id, pid, qty, cost)
                    )

            st.success(
                f"Purchase #{purchase_id} recorded. Stock increased."
            )

        except mysql.connector.Error as exc:
            show_error(exc)

    st.divider()
    st.markdown("### Purchase history")

    rows = fetch_all("""
        SELECT pu.Purchase_ID,pu.Purchase_Date,
               s.Name AS Supplier,
               COUNT(pi.Product_ID) AS Different_Products,
               COALESCE(SUM(pi.Quantity),0) AS Units
        FROM Purchase pu
        JOIN Supplier s ON s.Supplier_ID=pu.Supplier_ID
        LEFT JOIN Purchase_Item pi
          ON pi.Purchase_ID=pu.Purchase_ID
        GROUP BY pu.Purchase_ID,pu.Purchase_Date,s.Name
        ORDER BY pu.Purchase_ID DESC
    """)

    st.dataframe(
        safe_df(rows),
        use_container_width=True,
        hide_index=True
    )

    delete_section(
        "purchase", rows,
        lambda x: f'#{x["Purchase_ID"]} · {x["Supplier"]} · {x["Purchase_Date"]}',
        "Purchase_ID", delete_purchase, "del_purchase"
    )


# ---------------- ORDERS AND SALES ----------------

def orders_page():

    st.title("Orders & sales")

    rows = fetch_all("""
        SELECT o.Order_ID,o.Order_Date,o.Status,
               o.Customer_ID,c.Phone,
               GROUP_CONCAT(
                   CONCAT(p.Name,' × ',oi.Quantity)
                   ORDER BY oi.Item_No SEPARATOR ', '
               ) Items,
               COALESCE(SUM(oi.Quantity*p.Price),0) Order_Total,
               s.Sale_ID,s.Sale_Date,s.Total_Amount
        FROM Orders o
        JOIN Customer c ON c.Customer_ID=o.Customer_ID
        LEFT JOIN Order_Item oi ON oi.Order_ID=o.Order_ID
        LEFT JOIN Product p ON p.Product_ID=oi.Product_ID
        LEFT JOIN Sale s ON s.Order_ID=o.Order_ID
        GROUP BY o.Order_ID,o.Order_Date,o.Status,
                 o.Customer_ID,c.Phone,
                 s.Sale_ID,s.Sale_Date,s.Total_Amount
        ORDER BY o.Order_ID DESC
    """)

    st.dataframe(
        safe_df(rows),
        use_container_width=True,
        hide_index=True
    )

    st.divider()
    st.markdown("### Update order status")

    editable = [
        r for r in rows
        if r["Status"] not in ("Cancelled", "Completed")
    ]

    if editable:

        selected = st.selectbox(
            "Choose order",
            editable,
            format_func=lambda x:
                f'Order #{x["Order_ID"]} · {x["Status"]}'
        )

        allowed = [
            "Pending", "Shipped", "Completed", "Cancelled"
        ]

        new_status = st.selectbox(
            "New status",
            allowed,
            index=allowed.index(selected["Status"])
        )

        if st.button("Update status", type="primary"):

            try:
                with transaction() as (_, cur):

                    cur.execute(
                        "UPDATE Orders SET Status=%s WHERE Order_ID=%s",
                        (new_status, selected["Order_ID"])
                    )

                st.success("Order status updated.")
                st.rerun()

            except mysql.connector.Error as exc:
                show_error(exc)

    else:
        st.info("There are no orders available for a status update.")

    delete_section(
        "cancelled order",
        [r for r in rows if r["Status"] == "Cancelled"],
        lambda x: f'#{x["Order_ID"]} · customer {x["Customer_ID"]}',
        "Order_ID", delete_order, "del_order"
    )


# ---------------- REPORTS ----------------

def analytics_page():

    st.title("Reports & SQL analytics")

    tab1, tab2, tab3, tab4 = st.tabs([
        "Inventory & subquery",
        "Customer activity",
        "Monthly sales",
        "Pending orders / index"
    ])

    with tab1:

        stock = fetch_all("""
            SELECT Product_ID,Name,Category,Stock
            FROM Product ORDER BY Stock
        """)

        st.markdown("#### Stock levels")

        st.dataframe(
            safe_df(stock),
            use_container_width=True,
            hide_index=True
        )

        above = fetch_all("""
            SELECT Product_ID,Name,Price
            FROM Product
            WHERE Price > (SELECT AVG(Price) FROM Product)
            ORDER BY Price DESC
        """)

        st.markdown("#### Products priced above average")

        st.dataframe(
            safe_df(above),
            use_container_width=True,
            hide_index=True
        )

        if stock:
            fig = px.bar(
                pd.DataFrame(stock),
                x="Name",
                y="Stock",
                title="Current stock by product"
            )
            st.plotly_chart(fig, use_container_width=True)

    with tab2:

        customers = fetch_all("""
            SELECT c.Customer_ID,c.Phone,
                   COUNT(o.Order_ID) AS Order_Count
            FROM Customer c
            JOIN Orders o ON o.Customer_ID=c.Customer_ID
            GROUP BY c.Customer_ID,c.Phone
            HAVING COUNT(o.Order_ID)>1
            ORDER BY Order_Count DESC
        """)

        st.markdown(
            "#### Customers with more than one order"
        )

        st.dataframe(
            safe_df(customers),
            use_container_width=True,
            hide_index=True
        )

    with tab3:

        monthly = fetch_all("""
            SELECT DATE_FORMAT(Sale_Date,'%Y-%m') AS Sales_Month,
                   SUM(Total_Amount) AS Monthly_Sales
            FROM Sale
            GROUP BY DATE_FORMAT(Sale_Date,'%Y-%m')
            ORDER BY Sales_Month
        """)

        st.markdown("#### Monthly sales totals")

        st.dataframe(
            safe_df(monthly),
            use_container_width=True,
            hide_index=True
        )

        if monthly:
            fig = px.line(
                pd.DataFrame(monthly),
                x="Sales_Month",
                y="Monthly_Sales",
                markers=True,
                title="Monthly sales revenue"
            )
            st.plotly_chart(fig, use_container_width=True)

    with tab4:

        pending = fetch_all("""
            SELECT o.Order_ID,o.Order_Date,c.Phone
            FROM Orders o
            JOIN Customer c ON c.Customer_ID=o.Customer_ID
            WHERE o.Status='Pending'
            ORDER BY o.Order_Date
        """)

        st.markdown("#### Pending orders")

        st.dataframe(
            safe_df(pending),
            use_container_width=True,
            hide_index=True
        )

        st.code(
            "EXPLAIN SELECT Order_ID, Order_Date "
            "FROM Orders WHERE Status='Pending';",
            language="sql"
        )

        explain = fetch_all(
            "EXPLAIN SELECT Order_ID, Order_Date "
            "FROM Orders WHERE Status=%s",
            ("Pending",)
        )

        st.dataframe(
            safe_df(explain),
            use_container_width=True,
            hide_index=True
        )


# ---------------- CUSTOMER WORKSPACE ----------------

def customer_page(user):

    st.title("Customer workspace")

    st.caption(
        f'Welcome, {user["username"]}. '
        'Browse products and track your purchases.'
    )

    tab_browse, tab_orders, tab_receipts = st.tabs([
        "Browse & order",
        "My orders",
        "My receipts"
    ])

    with tab_browse:

        search = st.text_input(
            "Search products", key="customer_search"
        )

        cats = fetch_all(
            "SELECT DISTINCT Category FROM Product "
            "WHERE Category IS NOT NULL ORDER BY Category"
        )

        cat = st.selectbox(
            "Category",
            ["All"] + [x["Category"] for x in cats],
            key="customer_category"
        )

        sql = """
            SELECT Product_ID,Name,Category,Price,Stock
            FROM Product WHERE Name LIKE %s
        """

        params = [f"%{search}%"]

        if cat != "All":
            sql += " AND Category=%s"
            params.append(cat)

        sql += " ORDER BY Name"

        products = fetch_all(sql, tuple(params))

        if not products:
            st.info("No products match your search.")

        else:

            cart = []

            for start in range(0, len(products), 3):

                cols = st.columns(3)

                for col, p in zip(cols, products[start:start+3]):

                    with col:

                        st.markdown(
                            f'<div class="panel">'
                            f'<b>{p["Name"]}</b>'
                            f'<p>{p["Category"] or "General"}</p>'
                            f'<h3>{money(p["Price"])}</h3>'
                            f'<p>{p["Stock"]} available</p>'
                            f'</div>',
                            unsafe_allow_html=True
                        )

                        qty = st.number_input(
                            f'Quantity · {p["Name"]}',
                            min_value=0,
                            max_value=int(p["Stock"]),
                            value=0,
                            key=f'cart_{p["Product_ID"]}'
                        )

                        if qty:
                            cart.append((
                                p["Product_ID"],
                                int(qty),
                                p["Name"],
                                float(p["Price"])
                            ))

            if cart:

                st.markdown("#### Your cart")

                st.dataframe(
                    pd.DataFrame([
                        {
                            "Product": n,
                            "Quantity": q,
                            "Unit price": money(price),
                            "Line total": money(q * price)
                        }
                        for _, q, n, price in cart
                    ]),
                    use_container_width=True,
                    hide_index=True
                )

                total = sum(
                    q * price for _, q, _, price in cart
                )

                st.markdown(
                    f"**Estimated total: {money(total)}**"
                )

                if st.button("Place order", type="primary"):

                    try:
                        with transaction() as (_, cur):

                            cur.execute(
                                """
                                INSERT INTO Orders
                                (Order_Date,Status,Customer_ID)
                                VALUES (%s,'Pending',%s)
                                """,
                                (date.today(), user["customer_id"])
                            )

                            oid = cur.lastrowid

                            for item_no, (pid, qty, _, _) in enumerate(
                                cart, start=1
                            ):

                                cur.execute(
                                    """
                                    INSERT INTO Order_Item
                                    (Order_ID,Item_No,Quantity,Product_ID)
                                    VALUES (%s,%s,%s,%s)
                                    """,
                                    (oid, item_no, qty, pid)
                                )

                        st.success(
                            f"Order #{oid} placed successfully."
                        )
                        st.rerun()

                    except mysql.connector.Error as exc:
                        show_error(exc)

    with tab_orders:

        orders = fetch_all("""
            SELECT o.Order_ID,o.Order_Date,o.Status,
                   COALESCE(SUM(oi.Quantity*p.Price),0) AS Order_Total
            FROM Orders o
            LEFT JOIN Order_Item oi ON oi.Order_ID=o.Order_ID
            LEFT JOIN Product p ON p.Product_ID=oi.Product_ID
            WHERE o.Customer_ID=%s
            GROUP BY o.Order_ID,o.Order_Date,o.Status
            ORDER BY o.Order_ID DESC
        """, (user["customer_id"],))

        st.dataframe(
            safe_df(orders),
            use_container_width=True,
            hide_index=True
        )

    with tab_receipts:

        receipts = fetch_all("""
            SELECT s.Sale_ID,s.Sale_Date,
                   s.Total_Amount,s.Order_ID
            FROM Sale s
            JOIN Orders o ON o.Order_ID=s.Order_ID
            WHERE o.Customer_ID=%s
            ORDER BY s.Sale_ID DESC
        """, (user["customer_id"],))

        st.markdown("#### Completed sale receipts")

        st.dataframe(
            safe_df(receipts),
            use_container_width=True,
            hide_index=True
        )


# ---------------- MAIN APPLICATION ----------------
def customers_page():
    st.title("Customers")
    st.caption("Manage registered customer information.")

    try:
        customers = fetch_all("""
            SELECT *
            FROM Customer
            ORDER BY Customer_ID DESC
        """)

        if customers:
            st.metric("Total Customers", len(customers))

            df = pd.DataFrame(customers)
            st.dataframe(
                df,
                use_container_width=True,
                hide_index=True
            )
        else:
            st.info("No customers found.")

        delete_section(
            "customer", customers,
            lambda x: f'{x["Customer_ID"]} · {x["Phone"]}',
            "Customer_ID", delete_customer, "del_customer"
        )

    except Exception as exc:
        st.error(f"Unable to load customers: {exc}")
        
def main():

    try:
        fetch_one("SELECT 1 AS ok")

    except mysql.connector.Error as exc:
        st.error(friendly_db_error(exc))
        st.stop()

    if "user" not in st.session_state:
        login_page()
        return

    user = st.session_state.user

    with st.sidebar:

        st.markdown("## 🛍️ RetailFlow")
        st.caption("INVENTORY · ORDERS · SALES")

        st.markdown(f'**{user["username"]}**')

        if user["role"] == "admin":

            st.caption("Administrator")

            pages = [
                "Overview",
                "Suppliers",
                "Products & inventory",
                "Purchases",
                "Customers",
                "Orders & sales",
                "Reports & analytics"
            ]

        else:

            st.caption("Customer")
            pages = ["Customer dashboard"]

        page = st.radio("WORKSPACE", pages)

        st.divider()

        if st.button("Sign out", use_container_width=True):
            del st.session_state.user
            st.rerun()

    if user["role"] == "admin":

        admin_pages = {
            "Overview": admin_overview,
            "Suppliers": suppliers_page,
            "Products & inventory": products_page,
            "Purchases": purchases_page,
            "Customers": customers_page,
            "Orders & sales": orders_page,
            "Reports & analytics": analytics_page
        }

        admin_pages[page]()

    else:
        customer_page(user)


if __name__ == "__main__":
    main()

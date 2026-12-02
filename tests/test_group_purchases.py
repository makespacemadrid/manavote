import json
import sqlite3
import os
from io import BytesIO
from unittest.mock import patch

import pytest

from app import app
from app.db.connection import set_db_path
from app.db.migrations import run_migrations
from app.services.group_purchase_service import (
    _component_names,
    _component_specs,
    _component_specs_from_fields,
    _shared_cost_specs,
    _allocate_shared_costs,
    _valid_deadline,
    _valid_product_url,
)
from app.web.routes import main_routes


@pytest.fixture
def group_purchase_client(tmp_path, monkeypatch):
    db_path = tmp_path / "group-purchases.db"
    previous_db_path = main_routes.DB_PATH
    previous_upload_folder = app.config["UPLOAD_FOLDER"]
    monkeypatch.setattr(main_routes, "DB_PATH", str(db_path))
    set_db_path(str(db_path))
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    app.config["UPLOAD_FOLDER"] = str(tmp_path / "uploads")
    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
    main_routes.init_db()
    client = app.test_client()
    with client.session_transaction() as user_session:
        user_session.update(member_id=1, username="admin", is_admin=1, lang="en")
    try:
        yield client, db_path
    finally:
        set_db_path(previous_db_path)
        app.config["UPLOAD_FOLDER"] = previous_upload_folder


def test_component_names_removes_blanks_and_duplicates():
    assert _component_names("AA\n\n aaa \naa\nAAA") == ["AA", "aaa"]
    assert _component_specs("AA | 2.50\nAAA | 3,75\naa | 4") == [("AA", 2.5), ("AAA", 3.75)]
    with pytest.raises(ValueError, match="Invalid component price"):
        _component_specs("AA | free")
    assert _component_specs_from_fields(["AA", "AAA"], ["2.5", "3.75"]) == [
        ("AA", 2.5),
        ("AAA", 3.75),
    ]
    assert _shared_cost_specs(["Shipping", "Tax"], ["12", "3.00"]) == [
        ("Shipping", 12.0),
        ("Tax", 3.0),
    ]


def test_deadline_and_url_validation():
    assert _valid_deadline("2026-12-31")
    assert not _valid_deadline("31/12/2026")
    assert _valid_product_url("https://example.com/batteries")
    assert not _valid_product_url("javascript:alert(1)")


def test_shared_costs_are_split_by_selection_value():
    debts = _allocate_shared_costs(
        [{"selection_amount": 30.0}, {"selection_amount": 70.0}],
        shared_cost_total=20.0,
    )
    assert debts == [
        {
            "selection_amount": 30.0,
            "selection_percentage": 30.0,
            "shared_cost_share": 6.0,
            "amount_owed": 36.0,
        },
        {
            "selection_amount": 70.0,
            "selection_percentage": 70.0,
            "shared_cost_share": 14.0,
            "amount_owed": 84.0,
        },
    ]


def test_group_purchase_migration_supports_quantities_per_member():
    conn = sqlite3.connect(":memory:")
    cursor = conn.cursor()
    cursor.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    cursor.execute("CREATE TABLE proposals (id INTEGER PRIMARY KEY, title TEXT, amount REAL, basic_supplies INTEGER)")
    cursor.execute("CREATE TABLE activity_log (id INTEGER PRIMARY KEY, description TEXT)")
    cursor.execute("CREATE TABLE members (id INTEGER PRIMARY KEY)")

    run_migrations(cursor)
    cursor.execute("INSERT INTO group_purchases (title, created_by) VALUES ('Batteries', 1)")
    purchase_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO group_purchase_components (group_purchase_id, name) VALUES (?, 'AA')",
        (purchase_id,),
    )
    component_id = cursor.lastrowid
    cursor.execute(
        "INSERT INTO group_purchase_quantities (component_id, member_id, quantity) VALUES (?, 1, 3)",
        (component_id,),
    )

    assert cursor.execute(
        "SELECT quantity FROM group_purchase_quantities WHERE component_id = ? AND member_id = 1",
        (component_id,),
    ).fetchone()[0] == 3


def test_group_purchase_list_leads_with_purchases_and_new_purchase_button(
    group_purchase_client,
):
    client, _ = group_purchase_client

    response = client.get("/group-purchases")

    assert response.status_code == 200
    assert b'href="/group-purchases/new"' in response.data
    assert b'id="title"' not in response.data


def test_new_group_purchase_page_contains_creation_form(group_purchase_client):
    client, _ = group_purchase_client

    response = client.get("/group-purchases/new")

    assert response.status_code == 200
    assert b'id="title"' in response.data
    assert b'href="/group-purchases"' in response.data


def test_member_can_create_purchase_and_update_quantity(group_purchase_client):
    client, db_path = group_purchase_client

    with patch.object(main_routes, "send_telegram_message", return_value=True) as telegram:
        response = client.post(
            "/group-purchases",
            data={
                "title": "Batteries",
                "description": "Bulk order",
                "component_name": ["AA", "AAA"],
                "component_price": ["2.50", "3.75"],
                "cost_label": ["Shipping", "Tax"],
                "cost_amount": ["12.00", "3.00"],
                "deadline": "2026-12-31",
                "url": "https://example.com/batteries",
                "payment_method": "Bank transfer: ES00 1234",
                "image": (BytesIO(b"\x89PNG\r\n\x1a\nimage-data"), "batteries.png"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
    telegram.assert_called_once()
    telegram_message = telegram.call_args.args[0]
    assert "New group purchase: Batteries" in telegram_message
    assert "AA: €2.50" in telegram_message
    assert "Deadline: 2026-12-31" in telegram_message
    assert "Shared costs: Shipping: €12.00, Tax: €3.00" in telegram_message
    assert response.status_code == 200
    assert b"Batteries" in response.data
    assert b"AA" in response.data
    assert b"2026-12-31" in response.data
    assert b"https://example.com/batteries" in response.data

    conn = sqlite3.connect(db_path)
    components = conn.execute(
        "SELECT id, name FROM group_purchase_components ORDER BY position"
    ).fetchall()
    component_id = components[0][0]
    purchase = conn.execute(
        "SELECT id, deadline, url, image_filename FROM group_purchases"
    ).fetchone()
    purchase_id = purchase[0]
    assert purchase[1:3] == ("2026-12-31", "https://example.com/batteries")
    assert purchase[3].startswith("group-")
    conn.close()

    response = client.post(
        f"/group-purchases/{purchase_id}/edit",
        data={
            "title": "Batteries bulk order",
            "description": "Updated details",
            "deadline": "2026-12-30",
            "url": "https://example.com/updated",
            "payment_method": "PayPal to buyer@example.com",
            f"component_name_{components[0][0]}": "AA",
            f"component_price_{components[0][0]}": "2.50",
            f"component_name_{components[1][0]}": "AAA",
            f"component_price_{components[1][0]}": "3.75",
            "cost_label": ["Shipping", "Tax"],
            "cost_amount": ["12.00", "3.00"],
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Batteries bulk order" in response.data
    assert b"PayPal to buyer@example.com" in response.data

    response = client.post(
        f"/group-purchases/{purchase_id}/quantity",
        data={"component_id": component_id, "quantity": 4},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"admin: 4" in response.data
    assert b"Total units" in response.data
    assert b"25.00" in response.data
    assert b"Shipping" in response.data

    response = client.post(
        f"/group-purchases/{purchase_id}/payments/1",
        data={"received": "1"},
        follow_redirects=True,
    )
    assert b"Received" in response.data

    with patch.object(main_routes, "send_telegram_message", return_value=True) as telegram:
        response = client.post(
            f"/group-purchases/{purchase_id}/status",
            data={"status": "ordered"},
            follow_redirects=True,
        )
        assert b"order placed" in response.data
        response = client.post(
            f"/group-purchases/{purchase_id}/status",
            data={"status": "received"},
            follow_redirects=True,
        )
    assert b"shipment received" in response.data
    assert telegram.call_count == 2
    assert "📦 Order placed" in telegram.call_args_list[0].args[0]
    assert "✅ Shipment received" in telegram.call_args_list[1].args[0]
    assert "Batteries bulk order" in telegram.call_args_list[1].args[0]


def test_invalid_purchase_keeps_submitted_values(group_purchase_client):
    client, _ = group_purchase_client

    response = client.post(
        "/group-purchases",
        data={"title": "Remember this title", "description": "Details", "components": ""},
    )

    assert response.status_code == 200
    assert b"Add a title and at least one component" in response.data
    assert b'value="Remember this title"' in response.data


def test_creator_can_delete_own_purchase(group_purchase_client):
    client, db_path = group_purchase_client
    client.post("/group-purchases", data={"title": "Creator order", "components": "Part"})
    conn = sqlite3.connect(db_path)
    purchase_id = conn.execute("SELECT id FROM group_purchases").fetchone()[0]
    conn.close()
    with client.session_transaction() as user_session:
        user_session["is_admin"] = 0

    page = client.get("/group-purchases")
    assert f'/group-purchases/{purchase_id}/edit'.encode() in page.data
    assert f'/group-purchases/{purchase_id}/delete'.encode() in page.data

    response = client.post(
        f"/group-purchases/{purchase_id}/delete",
        follow_redirects=True,
    )
    assert b"Group purchase deleted" in response.data
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM group_purchases").fetchone()[0] == 0
    conn.close()


def test_only_creator_can_edit_status_and_payments(group_purchase_client):
    client, db_path = group_purchase_client
    client.post("/group-purchases", data={"title": "Order", "components": "Part"})
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO members (username, password_hash, is_admin) VALUES ('other', 'x', 0)"
    )
    other_id = conn.execute("SELECT id FROM members WHERE username = 'other'").fetchone()[0]
    purchase_id = conn.execute("SELECT id FROM group_purchases").fetchone()[0]
    conn.commit()
    conn.close()
    with client.session_transaction() as user_session:
        user_session.update(member_id=other_id, username="other", is_admin=0)

    edit_response = client.get(f"/group-purchases/{purchase_id}/edit", follow_redirects=True)
    status_response = client.post(
        f"/group-purchases/{purchase_id}/status",
        data={"status": "ordered"},
        follow_redirects=True,
    )
    delete_response = client.post(
        f"/group-purchases/{purchase_id}/delete",
        follow_redirects=True,
    )

    assert b"Only the creator or an admin can edit" in edit_response.data
    assert b"Invalid status change" in status_response.data
    assert b"Only the creator or an admin can delete" in delete_response.data
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT status FROM group_purchases").fetchone()[0] == "open"
    conn.close()


def test_admin_can_edit_and_delete_another_members_purchase(group_purchase_client):
    client, db_path = group_purchase_client
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO members (username, password_hash, is_admin) VALUES ('creator', 'x', 0)"
    )
    creator_id = conn.execute("SELECT id FROM members WHERE username = 'creator'").fetchone()[0]
    conn.execute(
        "INSERT INTO group_purchases (title, created_by, image_filename) VALUES (?, ?, ?)",
        ("Member order", creator_id, "group-test.png"),
    )
    purchase_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO group_purchase_components (group_purchase_id, name, unit_price) VALUES (?, 'Part', 2.5)",
        (purchase_id,),
    )
    component_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO group_purchase_quantities (component_id, member_id, quantity) VALUES (?, ?, 2)",
        (component_id, creator_id),
    )
    conn.execute(
        "INSERT INTO group_purchase_payments (group_purchase_id, member_id) VALUES (?, ?)",
        (purchase_id, creator_id),
    )
    conn.execute(
        "INSERT INTO group_purchase_shared_costs (group_purchase_id, label, amount) VALUES (?, 'Shipping', 3)",
        (purchase_id,),
    )
    conn.commit()
    conn.close()
    image_path = app.config["UPLOAD_FOLDER"] + "/group-test.png"
    with open(image_path, "wb") as image:
        image.write(b"test")

    page = client.get("/group-purchases")
    assert f'/group-purchases/{purchase_id}/edit'.encode() in page.data
    assert f'/group-purchases/{purchase_id}/delete'.encode() in page.data

    edit_response = client.post(
        f"/group-purchases/{purchase_id}/edit",
        data={
            "title": "Admin corrected order",
            f"component_name_{component_id}": "Corrected part",
            f"component_price_{component_id}": "4.50",
        },
        follow_redirects=True,
    )
    assert b"Group purchase updated" in edit_response.data
    assert b"Admin corrected order" in edit_response.data

    delete_response = client.post(
        f"/group-purchases/{purchase_id}/delete",
        follow_redirects=True,
    )
    assert b"Group purchase deleted" in delete_response.data
    assert not os.path.exists(image_path)

    conn = sqlite3.connect(db_path)
    for table in (
        "group_purchase_quantities",
        "group_purchase_payments",
        "group_purchase_shared_costs",
        "group_purchase_components",
        "group_purchases",
    ):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    conn.close()


def test_creator_can_edit_purchase_after_order_is_placed(group_purchase_client):
    client, db_path = group_purchase_client
    client.post("/group-purchases", data={"title": "Placed order", "components": "Part"})
    conn = sqlite3.connect(db_path)
    purchase_id = conn.execute("SELECT id FROM group_purchases").fetchone()[0]
    component_id = conn.execute("SELECT id FROM group_purchase_components").fetchone()[0]
    conn.execute("UPDATE group_purchases SET status = 'ordered' WHERE id = ?", (purchase_id,))
    conn.commit()
    conn.close()

    page = client.get("/group-purchases")
    assert f'/group-purchases/{purchase_id}/edit'.encode() in page.data

    response = client.post(
        f"/group-purchases/{purchase_id}/edit",
        data={
            "title": "Corrected placed order",
            f"component_name_{component_id}": "Corrected part",
            f"component_price_{component_id}": "3.50",
        },
        follow_redirects=True,
    )

    assert b"Group purchase updated" in response.data
    conn = sqlite3.connect(db_path)
    assert conn.execute(
        "SELECT title, status FROM group_purchases WHERE id = ?", (purchase_id,)
    ).fetchone() == ("Corrected placed order", "ordered")
    conn.close()


def test_admin_panel_lists_group_purchase_actions(group_purchase_client):
    client, _ = group_purchase_client
    client.post("/group-purchases", data={"title": "Admin-managed order", "components": "Part"})

    response = client.get("/admin?tab=group_purchases")

    assert response.status_code == 200
    assert b'data-section="group_purchases"' in response.data
    assert b'href="/admin?tab=group_purchases#group_purchases"' in response.data
    assert b"Admin-managed order" in response.data
    assert b'/group-purchases/1/edit' in response.data
    assert b'/group-purchases/1/delete' in response.data


def test_admin_panel_delete_returns_to_group_purchase_section(group_purchase_client):
    client, db_path = group_purchase_client
    client.post("/group-purchases", data={"title": "Delete in admin", "components": "Part"})

    response = client.post(
        "/group-purchases/1/delete",
        data={"return_to": "admin"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/admin?tab=group_purchases")
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM group_purchases").fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize('status', ['open', 'ordered', 'received'])
def test_edit_adds_components_without_changing_existing_selections(group_purchase_client, status):
    client, db_path = group_purchase_client
    client.post('/group-purchases', data={'title': 'Order', 'components': 'AA | 2'})
    conn = sqlite3.connect(db_path)
    purchase_id, component_id = conn.execute('SELECT group_purchase_id, id FROM group_purchase_components').fetchone()
    conn.execute('UPDATE group_purchases SET status = ?', (status,))
    conn.execute('INSERT INTO group_purchase_quantities (component_id, member_id, quantity) VALUES (?, 1, 3)', (component_id,))
    conn.commit()
    conn.close()
    page = client.get(f'/group-purchases/{purchase_id}/edit')
    assert b'data-add-group-component' in page.data
    response = client.post(f'/group-purchases/{purchase_id}/edit', data={
        'title': 'Updated order', f'component_name_{component_id}': 'AA',
        f'component_price_{component_id}': '2', 'new_component_name': ['AAA', 'Charger'],
        'new_component_price': ['3.75', '12'],
    })
    assert response.status_code == 302
    conn = sqlite3.connect(db_path)
    rows = conn.execute('SELECT id, name, unit_price, position FROM group_purchase_components ORDER BY position').fetchall()
    assert rows[0][:3] == (component_id, 'AA', 2)
    assert [(row[1], row[2]) for row in rows] == [('AA', 2), ('AAA', 3.75), ('Charger', 12)]
    assert rows[0][3] < rows[1][3] < rows[2][3]
    assert conn.execute('SELECT component_id, quantity FROM group_purchase_quantities').fetchall() == [(component_id, 3)]
    assert conn.execute('SELECT status FROM group_purchases').fetchone()[0] == status
    conn.close()


@pytest.mark.parametrize('names,prices,message', [
    (['AAA'], ['-1'], 'Invalid component name or price'),
    (['AAA'], ['nan'], 'Invalid component name or price'),
    (['AAA'], ['free'], 'Invalid component name or price'),
    (['AAA'], [], 'Invalid component name or price'),
    (['aa'], ['2'], 'Duplicate component name'),
    (['AAA', 'aaa'], ['2', '3'], 'Duplicate component name'),
    ([f'Part {i}' for i in range(30)], ['1'] * 30, 'at most 30 components'),
])
def test_edit_rejects_invalid_additions_atomically_and_retains_draft(group_purchase_client, names, prices, message):
    client, db_path = group_purchase_client
    client.post('/group-purchases', data={'title': 'Order', 'components': 'AA | 2'})
    conn = sqlite3.connect(db_path)
    purchase_id, component_id = conn.execute('SELECT group_purchase_id, id FROM group_purchase_components').fetchone()
    conn.close()
    response = client.post(f'/group-purchases/{purchase_id}/edit', data={
        'title': 'Draft order', f'component_name_{component_id}': 'AA',
        f'component_price_{component_id}': '4', 'new_component_name': names, 'new_component_price': prices,
    })
    assert response.status_code == 200
    assert message.encode() in response.data
    assert b'Draft order' in response.data
    assert b'name="component_price_' in response.data and b'value="4"' in response.data
    if prices:
        assert names[0].encode() in response.data
    conn = sqlite3.connect(db_path)
    assert conn.execute('SELECT title FROM group_purchases').fetchone() == ('Order',)
    assert conn.execute('SELECT name, unit_price FROM group_purchase_components').fetchall() == [('AA', 2)]
    conn.close()


def test_join_limit_counts_members_not_components_and_closes_joining(group_purchase_client):
    from app.services import group_purchase_service as groups
    client, path = group_purchase_client
    response = client.post('/group-purchases', data={'title': 'Limited order', 'components': 'AA | 2\nAAA | 3', 'join_member_limit': '2'})
    assert response.status_code == 302
    conn = sqlite3.connect(path); conn.row_factory = sqlite3.Row
    conn.executemany("INSERT INTO members(id,username,password_hash) VALUES (?,?,'x')", [(2, 'second'), (3, 'third')]); conn.commit()
    purchase_id = conn.execute('SELECT id FROM group_purchases').fetchone()[0]
    components = conn.execute('SELECT id FROM group_purchase_components ORDER BY id').fetchall()
    groups.set_quantity(conn, purchase_id=purchase_id, component_id=components[0]['id'], member_id=2, quantity=5)
    groups.set_quantity(conn, purchase_id=purchase_id, component_id=components[1]['id'], member_id=2, quantity=8)
    assert conn.execute('SELECT status FROM group_purchases').fetchone()[0] == 'open'
    groups.set_quantity(conn, purchase_id=purchase_id, component_id=components[0]['id'], member_id=3, quantity=1)
    assert conn.execute('SELECT status FROM group_purchases').fetchone()[0] == 'closed'
    with pytest.raises(ValueError, match='Component not found'):
        groups.set_quantity(conn, purchase_id=purchase_id, component_id=components[0]['id'], member_id=1, quantity=1)
    groups.update_status(conn, purchase_id=purchase_id, member_id=1, status='ordered')
    conn.close()


@pytest.mark.parametrize('limit', ['0', '-1', '2.5', 'invalid', '10001'])
def test_invalid_join_limit_retains_purchase_form(group_purchase_client, limit):
    client, path = group_purchase_client
    response = client.post('/group-purchases', data={'title': 'Draft limited order', 'components': 'AA', 'join_member_limit': limit})
    assert response.status_code == 200 and b'Draft limited order' in response.data
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM group_purchases').fetchone()[0] == 0


def test_join_limit_serializes_concurrent_members(group_purchase_client):
    from concurrent.futures import ThreadPoolExecutor
    from app.services import group_purchase_service as groups
    client, path = group_purchase_client
    client.post('/group-purchases', data={'title': 'Only one', 'components': 'AA', 'join_member_limit': '1'})
    with sqlite3.connect(path) as conn:
        conn.executemany("INSERT INTO members(id,username,password_hash) VALUES (?,?,'x')", [(2, 'second'), (3, 'third')])
        purchase_id, component_id = conn.execute('SELECT group_purchase_id,id FROM group_purchase_components').fetchone()
    def join(member_id):
        conn = sqlite3.connect(path); conn.row_factory = sqlite3.Row
        try:
            groups.set_quantity(conn, purchase_id=purchase_id, component_id=component_id, member_id=member_id, quantity=1)
            return True
        except ValueError:
            return False
        finally:
            conn.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(join, [2,3])) == [False, True]
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM group_purchase_quantities').fetchone()[0] == 1


def test_amount_cap_includes_shared_costs_and_rolls_back_overshoot(group_purchase_client):
    from app.services import group_purchase_service as groups
    client, path = group_purchase_client
    client.post('/group-purchases', data={'title': 'Capped order', 'components': 'Part | 30', 'cost_label': ['Shipping'], 'cost_amount': ['5'], 'cap_at_125': '1'})
    conn = sqlite3.connect(path); conn.row_factory = sqlite3.Row
    purchase_id, component_id = conn.execute('SELECT group_purchase_id,id FROM group_purchase_components').fetchone()
    groups.set_quantity(conn, purchase_id=purchase_id, component_id=component_id, member_id=1, quantity=3)
    assert groups.build_purchase_page(conn, 1)[0]['order_total'] == 95
    with pytest.raises(ValueError, match='cannot exceed'):
        groups.set_quantity(conn, purchase_id=purchase_id, component_id=component_id, member_id=1, quantity=5)
    assert conn.execute('SELECT quantity FROM group_purchase_quantities').fetchone()[0] == 3
    assert conn.execute('SELECT status FROM group_purchases').fetchone()[0] == 'open'
    groups.set_quantity(conn, purchase_id=purchase_id, component_id=component_id, member_id=1, quantity=4)
    assert conn.execute('SELECT status FROM group_purchases').fetchone()[0] == 'closed'
    assert groups.build_purchase_page(conn, 1)[0]['order_total'] == 125
    conn.close()


def test_amount_cap_serializes_last_slot_and_uses_decimal_cents(group_purchase_client):
    from concurrent.futures import ThreadPoolExecutor
    from app.services import group_purchase_service as groups
    client, path = group_purchase_client
    client.post('/group-purchases', data={'title': 'Cents', 'components': 'Part | 62.45', 'cost_label': ['Shipping'], 'cost_amount': ['0.10'], 'cap_at_125': '1'})
    with sqlite3.connect(path) as conn:
        conn.executemany("INSERT INTO members(id,username,password_hash) VALUES (?,?,'x')", [(2,'second'), (3,'third')])
        purchase_id, component_id = conn.execute('SELECT group_purchase_id,id FROM group_purchase_components').fetchone()
    def join(member_id):
        conn = sqlite3.connect(path); conn.row_factory = sqlite3.Row
        try:
            groups.set_quantity(conn, purchase_id=purchase_id, component_id=component_id, member_id=member_id, quantity=1)
            return True
        except ValueError:
            return False
        finally:
            conn.close()
    with ThreadPoolExecutor(max_workers=3) as pool:
        assert sorted(pool.map(join, [1,2,3])) == [False, True, True]
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT SUM(quantity) FROM group_purchase_quantities').fetchone()[0] == 2
        assert conn.execute('SELECT status FROM group_purchases').fetchone()[0] == 'closed'


def test_enabling_cap_or_increasing_prices_cannot_exceed_limit(group_purchase_client):
    from app.services import group_purchase_service as groups
    client, path = group_purchase_client
    client.post('/group-purchases', data={'title': 'Original', 'components': 'Part | 60'})
    conn = sqlite3.connect(path); conn.row_factory = sqlite3.Row
    purchase_id, component_id = conn.execute('SELECT group_purchase_id,id FROM group_purchase_components').fetchone()
    groups.set_quantity(conn, purchase_id=purchase_id, component_id=component_id, member_id=1, quantity=2)
    conn.close()
    response = client.post(f'/group-purchases/{purchase_id}/edit', data={
        'title': 'Draft', f'component_name_{component_id}': 'Part', f'component_price_{component_id}': '63', 'cap_at_125': '1',
    })
    assert response.status_code == 200 and b'Draft' in response.data and 'cannot exceed'.encode() in response.data
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT title,cap_at_125,status FROM group_purchases').fetchone() == ('Original',0,'open')
        assert conn.execute('SELECT unit_price FROM group_purchase_components').fetchone()[0] == 60
    response = client.post(f'/group-purchases/{purchase_id}/edit', data={
        'title': 'Capped', f'component_name_{component_id}': 'Part', f'component_price_{component_id}': '62.50', 'cap_at_125': '1',
    })
    assert response.status_code == 302
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT cap_at_125,status FROM group_purchases').fetchone() == (1,'closed')


def test_disabled_amount_cap_and_combined_member_limit(group_purchase_client):
    from app.services import group_purchase_service as groups
    client, path = group_purchase_client
    client.post('/group-purchases', data={'title': 'Uncapped', 'components': 'Part | 126'})
    conn = sqlite3.connect(path); conn.row_factory = sqlite3.Row
    purchase_id, component_id = conn.execute('SELECT group_purchase_id,id FROM group_purchase_components').fetchone()
    groups.set_quantity(conn, purchase_id=purchase_id, component_id=component_id, member_id=1, quantity=1)
    assert conn.execute('SELECT status FROM group_purchases').fetchone()[0] == 'open'
    conn.close()
    client.post('/group-purchases', data={'title': 'Both', 'components': 'Part | 10', 'cap_at_125':'1', 'join_member_limit':'1'})
    conn = sqlite3.connect(path); conn.row_factory = sqlite3.Row
    purchase_id, component_id = conn.execute('SELECT group_purchase_id,id FROM group_purchase_components ORDER BY id DESC').fetchone()
    groups.set_quantity(conn, purchase_id=purchase_id, component_id=component_id, member_id=1, quantity=1)
    assert conn.execute('SELECT status FROM group_purchases WHERE id=?', (purchase_id,)).fetchone()[0] == 'closed'
    conn.close()

@pytest.mark.parametrize('status',['open','closed','ordered','received'])
@pytest.mark.parametrize('language',['en','es'])
def test_purchase_summary_uses_own_allocated_share_and_real_status(group_purchase_client,status,language):
    import re
    client,path=group_purchase_client
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO members(id,username,password_hash) VALUES (2,'member-two','unused')")
        conn.execute('INSERT INTO group_purchases(id,title,created_by,status,cap_at_125,join_member_limit) VALUES (1,\'Parts\',1,?,1,4)',(status,))
        conn.execute("INSERT INTO group_purchase_components(id,group_purchase_id,name,unit_price) VALUES (1,1,'Connectors',3)")
        conn.executemany('INSERT INTO group_purchase_quantities(component_id,member_id,quantity) VALUES (1,?,?)',[(1,2),(2,1)])
        conn.execute("INSERT INTO group_purchase_shared_costs(group_purchase_id,label,amount) VALUES (1,'Shipping',4)")
    with client.session_transaction() as session:session['lang']=language
    html=client.get('/group-purchases').get_data(as_text=True)
    summary=re.search(r'<dl class="purchase-summary">(.*?)</dl>',html,re.S).group(1)
    assert '€13.00' in summary and '€8.67' in summary and '€112.00' in summary
    assert '2 / 4' in summary
    assert f'status-{ "active" if status=="open" else status }' in html
    assert 'class="purchase-debts-table"' in html
    assert html.count('data-label=') == 8
    with sqlite3.connect(path) as conn:
        conn.execute('INSERT INTO group_purchase_payments(group_purchase_id,member_id) VALUES (1,1)')
    paid=client.get('/group-purchases').get_data(as_text=True)
    paid_summary=re.search(r'<dl class="purchase-summary">(.*?)</dl>',paid,re.S).group(1)
    assert ('Received' if language=='en' else 'Recibido') in paid_summary


def test_purchase_summary_does_not_show_another_members_debt(group_purchase_client):
    import re
    client,path=group_purchase_client
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO members(id,username,password_hash) VALUES (2,'new-member','unused')")
        conn.execute("INSERT INTO group_purchases(id,title,created_by) VALUES (1,'Parts',1)")
        conn.execute("INSERT INTO group_purchase_components(id,group_purchase_id,name,unit_price) VALUES (1,1,'Connectors',3)")
        conn.execute('INSERT INTO group_purchase_quantities(component_id,member_id,quantity) VALUES (1,1,2)')
    with client.session_transaction() as session:session.update(member_id=2,username='new-member',is_admin=False,lang='en')
    html=client.get('/group-purchases').get_data(as_text=True)
    summary=re.search(r'<dl class="purchase-summary">(.*?)</dl>',html,re.S).group(1)
    assert '€6.00' in summary and '<dt>Your share</dt><dd>€0.00</dd>' in summary
    assert 'No selection yet' in summary
    assert 'Order management' not in html


def test_percentage_purchase_splits_fixed_total_between_participants(group_purchase_client):
    from app.db.connection import get_db
    from app.services.group_purchase_service import build_purchase_page
    _, db_path = group_purchase_client
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    for name in ("u2", "u3"):
        conn.execute("INSERT INTO members (username, password_hash) VALUES (?, 'x')", (name,))
    pid = conn.execute("INSERT INTO group_purchases (title, created_by, contribution_type) VALUES ('P', 1, 'percentage')").lastrowid
    cid = conn.execute("INSERT INTO group_purchase_components (group_purchase_id, name, unit_price, position) VALUES (?, 'Item', 150, 0)", (pid,)).lastrowid
    for member_id in (1, 2, 3):
        conn.execute("INSERT INTO group_purchase_quantities (component_id, member_id, quantity) VALUES (?, ?, 1)", (cid, member_id))
    conn.commit()
    purchase = build_purchase_page(conn, 1)[0]
    assert purchase["order_total"] == 150
    assert [d["amount_owed"] for d in purchase["debts"]] == [50.0, 50.0, 50.0]
    assert sum(d["amount_owed"] for d in purchase["debts"]) == 150


@pytest.mark.parametrize(("unit_price", "shared_cost", "expected"), [
    (0, 1649, [824.50, 824.50]),
    (0.01, 0.01, [0.01, 0.01]),
    (0, 1649.01, [824.51, 824.50]),
])
def test_percentage_purchase_splits_full_total_in_web_and_mcp(
    group_purchase_client, monkeypatch, unit_price, shared_cost, expected,
):
    from app import mcp_server
    from app.services.group_purchase_service import build_purchase_page

    _, db_path = group_purchase_client
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        member_id = conn.execute(
            "INSERT INTO members (username, password_hash) VALUES ('Julian', 'x')"
        ).lastrowid
        purchase_id = conn.execute(
            "INSERT INTO group_purchases (title, created_by, contribution_type) VALUES ('Makera', 1, 'percentage')"
        ).lastrowid
        component_id = conn.execute(
            "INSERT INTO group_purchase_components (group_purchase_id, name, unit_price) VALUES (?, 'Makera', ?)",
            (purchase_id, unit_price),
        ).lastrowid
        conn.executemany(
            "INSERT INTO group_purchase_quantities (component_id, member_id, quantity) VALUES (?, ?, 1)",
            [(component_id, 1), (component_id, member_id)],
        )
        conn.execute(
            "INSERT INTO group_purchase_shared_costs (group_purchase_id, label, amount) VALUES (?, 'Shared', ?)",
            (purchase_id, shared_cost),
        )
        conn.commit()
        web_purchase = build_purchase_page(conn, member_id)[0]

    monkeypatch.setattr(mcp_server, "DB_PATH", db_path)
    response = mcp_server.execute_tool_command("list_group_purchases", {})
    mcp_purchase = json.loads(response["result"]["content"][0]["text"])["group_purchases"][0]

    assert float(web_purchase["order_total"]) == mcp_purchase["total_cost"] == round(sum(expected), 2)
    for participants in (web_purchase["debts"], mcp_purchase["participants"]):
        assert [person["amount_owed"] for person in participants] == expected
        assert round(sum(person["shared_cost_share"] for person in participants), 2) == shared_cost

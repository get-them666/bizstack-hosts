import pathlib

def test_public_book_route_and_fields_present():
    main = pathlib.Path('main.py').read_text(encoding='utf-8')
    html = pathlib.Path('templates/book.html').read_text(encoding='utf-8')
    idx = pathlib.Path('templates/index.html').read_text(encoding='utf-8')
    assert '@app.post("/api/public/book")' in main
    assert 'def _create_public_booking' in main
    assert "website-booking" in main
    assert 'Bedrooms / Bathrooms or Sq Ft' in html
    assert 'Access / Lockbox Notes' in html
    assert 'name="property_details"' in html
    assert 'name="access_notes"' in html
    assert 'Turnover Cleaning' in html and 'Deep Clean' in html and 'Linen Restock' in html and 'Inspection' in html
    assert 'href="/book"' in idx

def test_chatbot_prompt_requires_db_booking_and_book_link():
    main = pathlib.Path('main.py').read_text(encoding='utf-8')
    assert 'https://bizstackperks.com/book' in main
    assert 'ONLY say the appointment is booked/scheduled after create_booking returns ok=true with a booking_id' in main

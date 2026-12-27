"""The owner's tags, stars, notes, names and corrections, with their history.

store.py makes changes, undoes them and redoes them. items.py ties an edit to a decoded item and
finds the item again after reprocessing. bulk.py changes a frozen list of items as a job. backup.py
copies the schema to a file and back.

store.write(), store.turn() and store.link() are the only ways to change an edit or its item. Each
takes the lock and then checks for itself that the item is in the search copy and that nobody
changed the value meanwhile. So no caller can skip a check, writes happen one after another, and
history numbers become visible in order.
"""

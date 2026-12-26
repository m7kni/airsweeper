"""The owner's tags, stars, notes, names and corrections, with their history.

store.py makes changes, undoes them and redoes them. items.py ties an edit to a decoded item and
finds the item again after reprocessing. bulk.py changes a frozen list of items as a job. backup.py
copies the schema to a file and back.

Every write takes store.lock() first. So writes happen one after another, a check and the write
after it cannot be split, and history numbers become visible in order.
"""

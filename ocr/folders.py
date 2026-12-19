"""The folder tree. Folders only exist in the database, the PDF files stay where they are."""
import unicodedata
from collections import defaultdict

from django.db.models import Count

from .models import Document, Folder


def sort_key(obj):
    # sort Ö like O
    name = str(obj)
    decomposed = unicodedata.normalize('NFD', name.casefold())
    return ''.join(c for c in decomposed if not unicodedata.combining(c)), name, obj.pk


def get_tree():
    """All folders, every folder is followed by its subfolders."""
    children = defaultdict(list)
    for folder in Folder.objects.all():
        children[folder.parent_id].append(folder)
    for folders in children.values():
        folders.sort(key=sort_key, reverse=True)
    tree = []
    stack = [(folder, None) for folder in children[None]]
    while stack:
        folder, parent = stack.pop()
        folder.depth = parent.depth + 1 if parent else 0
        folder.path = f'{parent.path} / {folder.name}' if parent else folder.name
        folder.has_children = folder.pk in children
        tree.append(folder)
        stack.extend((child, folder) for child in children.get(folder.pk, []))
    return tree


def subtree_ids(tree, folder_id):
    """The id of a folder and of all folders below."""
    ids = set()
    for folder in tree:
        if folder.pk == folder_id or folder.parent_id in ids:
            ids.add(folder.pk)
    return ids


def get_tree_for(user):
    """The tree with the number of documents the user can see, including those in subfolders."""
    numbers = dict(
        Document.objects.visible_to(user).order_by().values_list('folder').annotate(Count('pk')))
    folders = get_tree()
    totals = defaultdict(int)
    for folder in reversed(folders):
        folder.number = numbers.get(folder.pk, 0) + totals[folder.pk]
        totals[folder.parent_id] += folder.number
    return {'folders': folders, 'without_folder': numbers.get(None, 0), 'all': sum(numbers.values())}

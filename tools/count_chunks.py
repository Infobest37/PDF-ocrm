import sqlite3
c = sqlite3.connect('file:graph.db?mode=ro', uri=True)
n = c.execute('select count(*) from page_embeddings').fetchone()[0]
print('чанков:', n, 'из ~35719')

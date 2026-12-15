BEGIN IMMEDIATE;
CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(body,content='memory',content_rowid='id');
CREATE TRIGGER IF NOT EXISTS mem_in AFTER INSERT ON memory BEGIN
  INSERT INTO words(rowid,body) VALUES(new.id,new.body);
END;
CREATE TRIGGER IF NOT EXISTS mem_out AFTER DELETE ON memory BEGIN
  INSERT INTO words(words,rowid,body) VALUES('delete',old.id,old.body);
END;
CREATE TRIGGER IF NOT EXISTS mem_change AFTER UPDATE OF body ON memory BEGIN
  INSERT INTO words(words,rowid,body) VALUES('delete',old.id,old.body);
  INSERT INTO words(rowid,body) VALUES(new.id,new.body);
END;
INSERT INTO words(words) SELECT 'rebuild' WHERE NOT EXISTS(SELECT 1 FROM settings WHERE k='indexed');
INSERT OR IGNORE INTO settings VALUES('indexed','1');
COMMIT;

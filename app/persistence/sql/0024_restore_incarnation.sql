ALTER TABLE knowledge_store_identity ADD COLUMN restore_incarnation TEXT NOT NULL
 DEFAULT '00000000000000000000000000000000'
 CHECK(length(restore_incarnation)=32 AND restore_incarnation NOT GLOB '*[^0-9a-f]*');
UPDATE knowledge_store_identity SET restore_incarnation=lower(hex(randomblob(16))) WHERE singleton=1;

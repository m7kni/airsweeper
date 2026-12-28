-- Shared by the first load and the owner's explicit embedding upgrade.
CREATE INDEX IF NOT EXISTS embedding_near_512 ON radio.embedding USING hnsw((vec::halfvec(512)) halfvec_cosine_ops) WHERE vector_dims(vec)=512;
CREATE INDEX IF NOT EXISTS embedding_near_768 ON radio.embedding USING hnsw((vec::halfvec(768)) halfvec_cosine_ops) WHERE vector_dims(vec)=768;

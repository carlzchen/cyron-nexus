// Neo4j constraints & indexes (data-model.md#neo4j-模型). Idempotent; applied by nexus_common.bootstrap.
CREATE CONSTRAINT company_id IF NOT EXISTS FOR (n:Company) REQUIRE n.id IS UNIQUE;
CREATE CONSTRAINT person_id IF NOT EXISTS FOR (n:Person) REQUIRE n.id IS UNIQUE;
CREATE CONSTRAINT trust_id IF NOT EXISTS FOR (n:Trust) REQUIRE n.id IS UNIQUE;
CREATE CONSTRAINT fund_id IF NOT EXISTS FOR (n:Fund) REQUIRE n.id IS UNIQUE;
CREATE CONSTRAINT rel_edge_key IF NOT EXISTS FOR ()-[r:REL]-() REQUIRE r.edge_key IS UNIQUE;
CREATE INDEX company_name IF NOT EXISTS FOR (n:Company) ON (n.name);
CREATE INDEX person_name IF NOT EXISTS FOR (n:Person) ON (n.name);
CREATE INDEX company_org IF NOT EXISTS FOR (n:Company) ON (n.org_id);
CREATE INDEX person_org IF NOT EXISTS FOR (n:Person) ON (n.org_id);

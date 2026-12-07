"""Plan nested, dependency-preserving species subgraphs without writing to Neo4j.

The planner records exact persistent-ID membership, projected graph fingerprints,
rule populations and expected witnesses. It does not create or time databases.
"""
import argparse
from collections import Counter
import getpass
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import time
import tempfile
from urllib.parse import urlsplit

from ..configuration import REPETITIONS, WARMUPS, inspect_database, verify_database
from ..integrity import FINGERPRINT_METHOD, canonical, file_digest, require_unique_node_ids, save_checkpoint
from ..progress import configure_logging, logger
from ..runner import source_hashes, utc
from ..analysis import witnesses
from . import rule7, targeted, updates

BATCH = 5000
SIZES = (0.25, 0.50, 0.75)
MIN_RATIO = 1.25
SPECIES = '''MATCH (n:DatabaseObject)-[:species]->(s:Species)
WITH DISTINCT n,s
RETURN s.dbId AS species,s.displayName AS name,count(*) AS associations
ORDER BY associations DESC,species'''
SEEDS = '''UNWIND $ids AS id
MATCH (s:DatabaseObject {dbId:id})<-[:species]-(n:DatabaseObject)
WHERE s:Species RETURN DISTINCT n.dbId AS node'''
NEIGHBORS = '''UNWIND $ids AS id
MATCH (n:DatabaseObject {dbId:id})--(m)
WHERE NOT n:Species RETURN DISTINCT m.dbId AS node'''
DEPENDENCIES = '''UNWIND $ids AS id
MATCH (n:DatabaseObject {dbId:id})-[r]->(m)
WHERE (n:DatabaseIdentifier AND type(r)='referenceDatabase')
   OR (n:DefinedSet AND type(r) IN ['hasMember','compartment','cellType'])
   OR (n:Pathway AND type(r)='hasEvent')
   OR type(r)='species'
RETURN DISTINCT m.dbId AS node'''
# These optional links retain external identifiers and molecular reference context.
# The target classes follow the documented Reactome class attributes. Required
# validation dependencies above intentionally do not restrict target classes.
CONTEXT_TARGETS = {
    'crossReference': 'DatabaseIdentifier',
    'referenceEntity': 'ReferenceEntity',
    'referenceGene': 'ReferenceDNASequence',
    'referenceSequence': 'ReferenceSequence',
    'referenceTranscript': 'ReferenceRNASequence',
}
REFINED_DEPENDENCIES = DEPENDENCIES.replace(
    'RETURN DISTINCT m.dbId AS node',
    '\n'.join(f"   OR (m:{label} AND type(r)='{kind}')"
              for kind, label in CONTEXT_TARGETS.items()) +
    '\nRETURN DISTINCT m.dbId AS node')
AUDIT_TYPES = sorted(set(CONTEXT_TARGETS) | {
    'referenceDatabase', 'hasMember', 'compartment', 'cellType', 'hasEvent', 'species'})
SCHEMA_AUDIT = """MATCH (a)-[r]->(b)
WHERE type(r) IN $types
RETURN type(r) AS relationship, labels(a) AS source_labels,
       labels(b) AS target_labels, count(*) AS relationships"""


def audit_schema(session, full_relationship_types):
    """Record observed endpoint label combinations, not assumed schema rules."""
    combinations = Counter()
    for record in rows(session, SCHEMA_AUDIT, {'types': AUDIT_TYPES}):
        kind = record['relationship']
        count = record['relationships']
        if kind not in AUDIT_TYPES or type(count) is not int or count <= 0:
            raise RuntimeError('Invalid relationship schema audit record.')
        combinations[(kind, tuple(sorted(record['source_labels'])),
                      tuple(sorted(record['target_labels'])))] += count
    totals = Counter()
    for (kind, _, _), count in combinations.items():
        totals[kind] += count
    if any(totals[k] != full_relationship_types.get(k, 0) for k in AUDIT_TYPES):
        raise RuntimeError('Schema audit relationship counts differ from the source scan.')
    return [dict(relationship=kind, source_labels=list(source), target_labels=list(target),
                 relationships=count,
                 validation_dependency=required_edge(kind, 'DatabaseIdentifier' in source,
                                                     'DefinedSet' in source, 'Pathway' in source),
                 reference_context=kind in CONTEXT_TARGETS and CONTEXT_TARGETS[kind] in target)
            for (kind, source, target), count in sorted(combinations.items())]


NODE_SCAN = 'MATCH (n) RETURN n.dbId AS identity,labels(n) AS labels,properties(n) AS properties'
EDGE_SCAN = ('MATCH (a)-[r]->(b) RETURN a.dbId AS start,b.dbId AS end,'
             'type(r) AS relationship_type,properties(r) AS properties')


def rows(session, query, params=None):
    """Stream read-only records and verify that no database writes occurred."""
    result = session.run('CYPHER 25\n'+query, parameters=params or {})
    for record in result:
        yield dict(record)
    summary = result.consume()
    if summary.counters.contains_updates or summary.counters.contains_system_updates:
        raise RuntimeError('Planning must not modify the database.')


def ids_for(session, query, ids):
    ids = sorted(ids)
    output = set()
    last = time.monotonic()
    for start in range(0, len(ids), BATCH):
        for row in rows(session,query,{'ids':ids[start:start+BATCH]}):
            node = row['node']
            if type(node) is not int:
                raise RuntimeError('Expected persistent integer dbId.')
            output.add(node)
        if time.monotonic()-last >= 10:
            step = {SEEDS:'Species seeds',NEIGHBORS:'Seed neighbors',DEPENDENCIES:'Dependency closure',REFINED_DEPENDENCIES:'Directed dependency closure'}.get(query,'Membership')
            logger.info('%s: %s / %s input identifiers',step,f'{min(start+BATCH,len(ids)):,}',f'{len(ids):,}')
            last = time.monotonic()
    return output


def prefixes(species):
    """Rank by observed association counts, not by validation timings."""
    if not species or any(type(r['species']) is not int or type(r['associations']) is not int
                          or r['associations'] <= 0 for r in species):
        raise RuntimeError('Missing or invalid linked species population.')
    ranked = sorted(species,key=lambda r:(-r['associations'],r['species']))
    if len({r['species'] for r in ranked}) != len(ranked):
        raise RuntimeError('Species identities must be unique.')
    total = sum(r['associations'] for r in ranked)
    cuts = {1}
    running = 0
    for i,r in enumerate(ranked,1):
        running += r['associations']
        for fraction in SIZES:
            if running-r['associations'] < fraction*total <= running:
                cuts.add(i)
    # Include the all-linked-species candidate; this is not the complete database.
    cuts.add(len(ranked))
    return ranked, sorted(cuts)


def closure(initial, dependencies, already_closed=()):
    """Expand required directed dependencies to a fixed point, never prune edges."""
    retained = set(already_closed)
    frontier = set(initial)-retained
    while frontier:
        retained.update(frontier)
        frontier = set(dependencies(frontier))-retained
    return retained


def candidate_memberships(session, species, cuts, refined=False):
    info = {r['node'] for r in rows(session,'MATCH (n:DBInfo) RETURN n.dbId AS node')}
    if len(info)!=1 or any(type(i) is not int for i in info):
        raise RuntimeError('Expected one persistent DBInfo record.')
    output = {}
    previous_seeds = set()
    retained = set()
    for length in cuts:
        selected = [r['species'] for r in species[:length]]
        seeds = ids_for(session,SEEDS,selected)
        if not previous_seeds <= seeds:
            raise RuntimeError('Species seed sets are not nested.')
        new_seeds = seeds-previous_seeds
        neighbors = set() if refined else ids_for(session,NEIGHBORS,new_seeds)
        initial = seeds | set(selected) | neighbors | info
        dependency_query = REFINED_DEPENDENCIES if refined else DEPENDENCIES
        retained = closure(initial,lambda front:ids_for(session,dependency_query,front),retained)
        name = f'prefix_{length}'
        output[name] = {'ids':retained.copy(),'species':selected,'seed_count':len(seeds),
                        'association_count':sum(r['associations'] for r in species[:length])}
        logger.info('%s: %s species, %s linked seed nodes, %s retained nodes',name,length,
                    f'{len(seeds):,}',f'{len(retained):,}')
        previous_seeds = seeds
    return output


class Fingerprint:
    """Same order-independent hash accumulation as the reference verifier."""
    def __init__(self):
        self.count = self.total = self.xor = 0

    def add(self, number):
        self.count += 1
        self.total = (self.total+number) % (1<<256)
        self.xor ^= number

    def value(self):
        return {'count':self.count,'sum_sha256':f'{self.total:064x}','xor_sha256':f'{self.xor:064x}'}


def record_number(record):
    value = dict(record)
    if 'labels' in value:
        if type(value['identity']) is not int:
            raise RuntimeError('Invalid node identity.')
        value['labels'] = sorted(value['labels'])
    elif any(type(value[k]) is not int for k in ('start','end')):
        raise RuntimeError('Invalid relationship endpoint.')
    raw = json.dumps(canonical(value),ensure_ascii=False,separators=(',',':')).encode('utf-8')
    return int.from_bytes(hashlib.sha256(raw).digest(),'big')


def required_edge(kind, source_is_identifier, source_is_set, source_is_pathway):
    return (kind=='species' or (source_is_identifier and kind=='referenceDatabase')
            or (source_is_set and kind in ('hasMember','compartment','cellType'))
            or (source_is_pathway and kind=='hasEvent'))


def project_witnesses(baseline, membership):
    """Project full witnesses onto a dependency-closed induced node set."""
    if baseline['R1']:
        raise RuntimeError('Projection assumes verified unique persistent dbId values.')
    projected = {'R1':[]}
    for rule in ('R2','R3','R4','R5','R6','R7'):
        result = []
        for row in baseline[rule]:
            fields = dict(row[1])
            if rule in ('R4','R5'):
                nodes = [n for n in targeted.unpack(fields['nodes']) if n in membership]
                if len(nodes)>1:
                    decoded = targeted.unpack(row)
                    decoded['nodes'] = nodes
                    result.extend(witnesses.normalize(rule,[decoded]))
            else:
                field = 'source' if rule=='R3' else 'node'
                if targeted.unpack(fields[field]) in membership:
                    result.append(row)
        projected[rule] = sorted(result,key=lambda row:json.dumps(row,ensure_ascii=False,separators=(',',':')))
    return projected


def measure_projection(session, candidates, baseline, expected_full, refined=False):
    """One source scan proves closure, counts induced edges and hashes exact records.

    Record hashes are calculated once, then accumulated for every containing set.
    No full graph materialization or relationship list is kept in Python memory.
    """
    members = {name:c['ids'] for name,c in candidates.items()}
    names = list(members)+['full']
    node_hash = {name:Fingerprint() for name in names}
    edge_hash = {name:Fingerprint() for name in names}
    counts = {name:Counter() for name in names}
    kinds = {name:Counter() for name in names}
    boundary = {name:Counter() for name in names[:-1]}
    identifiers,refdbs,sets,pathways,complete,complete_sources = (set() for _ in range(6))
    context_targets = {label: set() for label in set(CONTEXT_TARGETS.values())} if refined else {}
    eligible_species = set()
    reference_degrees = {name:Counter() for name in names}
    set_targets = {kind:{} for kind in ('hasMember','compartment','cellType')}
    last = time.monotonic()
    for record in rows(session,NODE_SCAN):
        node,labels,props = record['identity'],set(record['labels']),record['properties']
        if 'DatabaseObject' not in labels:
            raise RuntimeError('Every node must carry DatabaseObject for indexed extraction.')
        number = record_number(record)
        if 'DatabaseIdentifier' in labels:
            identifiers.add(node)
            if props.get('identifier') is not None: complete.add(node)
        if 'ReferenceDatabase' in labels: refdbs.add(node)
        if 'DefinedSet' in labels: sets.add(node)
        if 'Pathway' in labels: pathways.add(node)
        if props.get('speciesName') is not None: eligible_species.add(node)
        for label, ids in context_targets.items():
            if label in labels: ids.add(node)
        for name in names:
            if name!='full' and node not in members[name]: continue
            node_hash[name].add(number)
            counts[name].update(labels)
            if props.get('speciesName') is not None: counts[name]['R7_eligible']+=1
        if node_hash['full'].count%100000==0 and time.monotonic()-last>=10:
            logger.info('Planning node scan: %s records',f"{node_hash['full'].count:,}")
            last=time.monotonic()
    for name,ids in members.items():
        if node_hash[name].count!=len(ids):
            raise RuntimeError(f'{name}: membership contains absent or nonunique nodes.')
    if node_hash['full'].value()!=expected_full['nodes']:
        raise RuntimeError('Source node fingerprint differs from the accepted experimental copy.')
    logger.info('PASS: source node fingerprint; scanning directed relationships')
    last=time.monotonic()
    for record in rows(session,EDGE_SCAN):
        a,b,kind = record['start'],record['end'],record['relationship_type']
        number = record_number(record)
        ref = kind=='referenceDatabase' and a in identifiers
        typed = ref and b in refdbs
        composite = typed and a in complete
        path = kind=='hasEvent' and a in pathways and b in pathways
        if composite: complete_sources.add(a)
        if a in sets and kind in set_targets:
            set_targets[kind].setdefault(a,set()).add(b)
        for name in names:
            if name!='full':
                if a not in members[name]: continue
                if b not in members[name]:
                    boundary[name][kind]+=1
                    if required_edge(kind,a in identifiers,a in sets,a in pathways):
                        raise RuntimeError(f'{name}: required {kind} relationship would be lost ({a}->{b}).')
                    if (refined and kind in CONTEXT_TARGETS
                            and b in context_targets[CONTEXT_TARGETS[kind]]):
                        raise RuntimeError(f'{name}: selected reference {kind} relationship would be lost ({a}->{b}).')
                    continue
            edge_hash[name].add(number)
            kinds[name][kind]+=1
            if ref: counts[name]['R2_reference_edges']+=1
            if typed: counts[name]['R3_typed_reference_edges']+=1
            if composite:
                counts[name]['R4_complete_reference_edges']+=1
                reference_degrees[name][b]+=1
            if a in sets and kind in set_targets: counts[name]['R5_'+kind+'_edges']+=1
            if kind=='species' and a in eligible_species: counts[name]['R7_species_edges']+=1
            if path: counts[name]['R6_pathway_edges']+=1
        if edge_hash['full'].count%100000==0 and time.monotonic()-last>=10:
            logger.info('Planning relationship scan: %s records',f"{edge_hash['full'].count:,}")
            last=time.monotonic()
    if edge_hash['full'].value()!=expected_full['relationships']:
        raise RuntimeError('Source relationship fingerprint differs from the accepted experimental copy.')
    output={}
    for name in names:
        c=counts[name]
        expected=baseline if name=='full' else project_witnesses(baseline,members[name])
        eligible={'R1':c['DatabaseObject'],'R2':c['DatabaseIdentifier'],
                  'R3':c['R3_typed_reference_edges'],
                  'R4':len(complete_sources if name=='full' else complete_sources & members[name]),
                  'R5':c['DefinedSet'],'R6':c['Pathway'],'R7':c['R7_eligible']}
        retained_sets = sets if name=='full' else sets & members[name]
        collection_stats = {}
        for kind, targets in set_targets.items():
            cardinalities = [len(targets.get(n, ())) for n in retained_sets]
            collection_stats[kind] = {'relationships':c['R5_'+kind+'_edges'],
                                      'distinct_targets_sum':sum(cardinalities),
                                      'maximum_cardinality':max(cardinalities,default=0),
                                      'empty_collections':cardinalities.count(0)}
        # One complete reference edge per eligible identifier makes this exact.
        # Otherwise a node may contribute more than one composite descriptor.
        r4_distinct = None
        if c['R4_complete_reference_edges']==eligible['R4']:
            r4_distinct = eligible['R4']-sum(len(targeted.unpack(dict(row[1])['nodes']))-1
                                             for row in expected['R4'])
        r5_distinct = eligible['R5']-sum(len(targeted.unpack(dict(row[1])['nodes']))-1
                                         for row in expected['R5'])
        output[name]={'nodes':node_hash[name].count,'relationships':edge_hash[name].count,
                      'label_counts':{k:v for k,v in sorted(c.items()) if not k.startswith(('R2_','R3_','R4_','R5_','R6_','R7_'))},
                      'rule_populations':eligible,
                      'reference_edges':c['R2_reference_edges'],'complete_reference_edges':c['R4_complete_reference_edges'],
                      'pathway_edges':c['R6_pathway_edges'],'relationship_types':dict(sorted(kinds[name].items())),
                      'omitted_outgoing_boundary_edges':dict(sorted(boundary.get(name,{}).items())),
                      'required_boundary_edges':0,
                      'selected_reference_boundary_edges':0 if refined else None,
                      'workload_characteristics':{
                          'R4_distinct_composite_identities':r4_distinct,
                          'R4_complete_reference_degree_by_target':dict(sorted(reference_degrees[name].items())),
                          'R5_distinct_descriptors':r5_distinct,'R5_collections':collection_stats,
                          'R7_eligible_source_species_edges':c['R7_species_edges']},
                      'expected_violations':{r:len(v) for r,v in expected.items()},
                      'witness_sha256':hashlib.sha256(json.dumps(expected,sort_keys=True,separators=(',',':')).encode()).hexdigest(),
                      'fingerprint':{'method':FINGERPRINT_METHOD,'nodes':node_hash[name].value(),'relationships':edge_hash[name].value()}}
    logger.info('PASS: source relationship fingerprint and all candidate dependency boundaries')
    return output


def select_pair(candidates, stats):
    """Choose using sizes and scope coverage only; never use observed latency."""
    full=stats['full']; options=[]
    names=list(candidates)
    for i,small in enumerate(names):
        for medium in names[i+1:]:
            a,b=stats[small],stats[medium]
            if not candidates[small]['ids'] < candidates[medium]['ids']: continue
            if not all(all(s['rule_populations'].values()) and s['pathway_edges']>0 for s in (a,b)): continue
            if any(b[k]<MIN_RATIO*a[k] or full[k]<MIN_RATIO*b[k] for k in ('nodes','relationships')): continue
            score=abs(a['nodes']/full['nodes']-.20)+abs(b['nodes']/full['nodes']-.55)
            options.append((score,small,medium))
    return list(min(options)[1:])+['full'] if options else None


def prerequisites(workspace,args):
    source,copy,copy_hash,baseline,_=updates.prerequisites(workspace,args)
    for rule in updates.CONFIGURATIONS:
        if updates.verify_completed(workspace,rule,copy_hash) is None:
            raise RuntimeError(f'Complete {rule} committed-update stage first.')
    return source,copy,copy_hash,baseline


def workload():
    configs=sum(len(v) for v in updates.CONFIGURATIONS.values())
    samples=configs*2*3
    return {'sizes':3,'configurations_per_size':configs,'modes':2,'fixed_scopes_per_rule':1,
            'measured_executions':samples*REPETITIONS,'warmups':samples*WARMUPS,'profiles':samples,
            'notes':'Read-only full and known-scope validation; no repeated committed updates at each size.'}


def run_plan(driver,workspace,copy,copy_hash,baseline,refined=False):
    folder=workspace/('scalability_plan_schema' if refined else 'scalability_plan')
    if folder.exists():
        raise RuntimeError('A scalability plan already exists. Preserve it; review its results before replanning.')
    started=time.monotonic()
    from neo4j import READ_ACCESS
    with driver.session(database=copy['database'],default_access_mode=READ_ACCESS) as session:
        verify_database(inspect_database(session),'baseline')
        require_unique_node_ids(session)
        species,cuts=prefixes(list(rows(session,SPECIES)))
        candidates=candidate_memberships(session,species,cuts,refined=refined)
        stats=measure_projection(session,candidates,baseline,copy['snapshot']['fingerprint'],refined=refined)
        schema_audit=audit_schema(session,stats['full']['relationship_types']) if refined else None
    selected=select_pair(candidates,stats)
    staging=Path(tempfile.mkdtemp(prefix='.scalability_plan_',dir=workspace))
    membership_file=staging/'memberships.json.gz'
    # The selected membership is also retained for the eventual verified extraction.
    with gzip.open(membership_file,'wt',encoding='utf-8') as stream:
        json.dump({name:sorted(c['ids']) for name,c in candidates.items()},stream,separators=(',',':'))
    for name,c in candidates.items():
        stats[name].update({k:v for k,v in c.items() if k!='ids'})
    plan={'status':'complete','planning_only':True,'captured_utc':utc(),'copy_sha256':copy_hash,
          'code_sha256':source_hashes(),'planner_sha256':file_digest(__file__),
          'memberships_sha256':file_digest(membership_file),'source_database':copy['database'],
          'species_ranking':species,'candidate_sizes':stats,'recommended_sizes':selected,
          'graph_construction':('directed_reference_and_required_dependency_closure' if refined else 'undirected_seed_neighborhood_and_required_dependency_closure'),
          'observed_relationship_schema':schema_audit,
          'reference_context_targets':CONTEXT_TARGETS if refined else None,
          'selection_policy':{'association_prefixes':[1,*SIZES,'all linked species'],
                              'min_adjacent_node_and_relationship_ratio':MIN_RATIO,'target_node_fractions':[.20,.55],
                              'scope':'Require nonzero populations for all rules and at least one pathway containment edge.',
                              'min_adjacent_rule_population_and_pathway_edge_ratio':None},
          'workload':workload(),'local_workspace_free_bytes':shutil.disk_usage(workspace).free,
          'planning_seconds':time.monotonic()-started,
          'limitations':'Species association counts overlap. Seed expansion and dependency closure may include other species and shared objects. Local workspace free space is not a measurement of Neo4j database-volume capacity.'}
    save_checkpoint(staging/'plan.json',plan)
    staging.rename(folder)
    for name,s in stats.items():
        logger.info('%s: %s nodes, %s relationships, scopes %s',name,f"{s['nodes']:,}",f"{s['relationships']:,}",s['rule_populations'])
    logger.info('Recommended sizes: %s',selected if selected else 'No suitable pair; review actual candidate populations.')
    logger.info('PASS: scalability planning complete; no database modifications. Report: %s',folder/'plan.json')
    return plan


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--refined',action='store_true',help='Use schema-audited directed dependency closure; preserve earlier plans.')
    parser.add_argument('--workspace',default='experiment_workspace')
    parser.add_argument('--uri',default='neo4j://127.0.0.1:7687')
    parser.add_argument('--user',default='neo4j')
    args=parser.parse_args(); workspace=Path(args.workspace).resolve()
    if urlsplit(args.uri).username or urlsplit(args.uri).password: parser.error('Do not include credentials in URI.')
    if not workspace.is_dir(): parser.error('Complete the previous stages first.')
    lock=workspace/'.running'
    with lock.open('x') as stream: stream.write(str(os.getpid()))
    try:
        configure_logging(workspace/'workflow.log')
        source,copy,copy_hash,baseline=prerequisites(workspace,args)
        from neo4j import GraphDatabase
        password=os.environ.get('NEO4J_PASSWORD') or getpass.getpass('Neo4j password: ')
        with GraphDatabase.driver(args.uri,auth=(args.user,password),disable_auto_commit_retries=True) as driver:
            driver.verify_connectivity(); rule7.confirm_target(driver,source,copy)
            run_plan(driver,workspace,copy,copy_hash,baseline,refined=args.refined)
    finally:
        lock.unlink(missing_ok=True)


if __name__=='__main__': main()

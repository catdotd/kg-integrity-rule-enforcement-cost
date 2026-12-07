// D, E and F participate in pathway cycles. The cycle involving a reaction is excluded.
CREATE (a:Pathway {dbId:601}), (b:Pathway {dbId:602}), (c:Pathway {dbId:603}),
       (d:Pathway {dbId:604}), (e:Pathway {dbId:605}), (f:Pathway {dbId:606}),
       (g:Pathway {dbId:607}), (h:Reaction {dbId:608}),
       (a)-[:hasEvent]->(b), (b)-[:hasEvent]->(c), (d)-[:hasEvent]->(d),
       (e)-[:hasEvent]->(f), (f)-[:hasEvent]->(e),
       (g)-[:hasEvent]->(h), (h)-[:hasEvent]->(g)

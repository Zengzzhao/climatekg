"""Generic proof queries derived from extraction rules, never gold quotations."""
import numpy as np
import re
from evidence_retrieval import PROOF_FACETS_V2,RELATION_FACETS,search_tokens

def f(label,query,side=None):return (label,query,side)

# A conservative second revision retains successful original conditions and
# only repairs rule coverage gaps; no entity/paper names occur in templates.
TARGETED_FACETS=dict(PROOF_FACETS_V2,**RELATION_FACETS)
TARGETED_FACETS.update({
 'proposes':[
  f('attribution','In this paper we construct or operationalize quantitative measurements, including borrowed measurements adapted for the current study.'),
  f('binding','The named measure is defined or introduced in this work, as a new indicator, a named variant, or an aggregate of explicitly computed quantitative scores.','target')],
 'modifies':[
  f('attribution','The current paper introduces an adaptation or modified version of the preceding indicator.'),
  f('change','The original indicator is modified through specific weighting, normalization, counting, scope or time-window changes.','target')],
 'applies':list(PROOF_FACETS_V2['applies'])+[
  f('calculation_use','The actual computed results of this measure are used, summed or aggregated into another indicator in the present study.','target')],
 'derived_from':[
  f('base','The original indicator is defined by a threshold, formula or quantitative rule.','target'),
  f('mechanism','Previously computed indicator values become the inputs for a different aggregation, threshold or multilevel construction.'),
  f('design','The named new indicator is constructed from those quantitative values using the revised mechanism.','source')],
 'improves_on':[
  f('limitation','These original indicators are limited to their existing evaluation task and cannot capture a specified dimension or capability, or suffer a specific bias.'),
  RELATION_FACETS['improves_on'][1],RELATION_FACETS['improves_on'][2],
  f('design','The named source indicator measures the missing evaluation capability or uses a concrete design that addresses the preceding limitation.','source')],
 'component_of':[
  PROOF_FACETS_V2['component_of'][0],
  f('bridge','A defined quantitative result enters the next measurement through division, normalization, weighting, summing, averaging, counting or thresholding.'),
  PROOF_FACETS_V2['component_of'][2]]})


class RuleQueriesMixin:
    def endpoint_anchors(self,source,target,match):
        anchors=super().endpoint_anchors(source,target,match)
        if not self.config.role_profile.startswith('context_'):return anchors
        anchors=anchors.astype(float)
        def terms(text):
            return {t[:-1] if t.endswith('s') else t for t in search_tokens(text) if t not in {'index','indicator','score','scores','number','count','counted'}}
        for side,name in enumerate((source,target)):
            words=terms(name)
            if len(words)<2:continue
            for j,u in enumerate(self.units):
                common=len(words & terms(u.text))
                if common>=2:anchors[side,j]=max(anchors[side,j],.5*common/len(words))
        before=anchors.copy()
        for j,u in enumerate(self.units[1:],1):
            previous=self.units[j-1]
            if u.section==previous.section and 0<=u.start-previous.end<400 and re.match(r'^(?:however|these|this|such|further|then|now|in contrast)\b',u.text,re.I):
                anchors[:,j]=np.maximum(anchors[:,j],.7*before[:,j-1])
        return anchors

    def facets_for(self, candidate):
        relation = candidate['relation']
        facets = PROOF_FACETS_V2.get(relation) or RELATION_FACETS.get(relation) or super().facets_for(candidate)
        extra = ' '.join(text for _, text, _ in TARGETED_FACETS.get(relation, facets))
        return [(label, text + ' ' + extra, side) for label, text, side in facets]

"""Weighted reciprocal rank fusion of the two RCEC retrieval channels."""
from dataclasses import replace

import numpy as np

from evidence_retrieval import minmax


def reciprocal_ranks(scores):
    order = np.argsort(-scores, kind='stable')
    ranks = np.empty(len(scores), dtype=float)
    ranks[order] = np.arange(1, len(scores) + 1)
    return 1 / (60 + ranks)


def weighted_rrf(sparse, dense, weight):
    return np.stack([
        minmax((1 - weight) * reciprocal_ranks(lexical) + weight * reciprocal_ranks(semantic))
        for lexical, semantic in zip(sparse, dense, strict=True)
    ])


class ScoreFusionMixin:
    def facet_affinities(self, candidate, anchors):
        config = self.config
        if not hasattr(self, '_channel_affinities'):
            self._channel_affinities = {}
        dense_config = replace(config, dense=1.)
        key = (candidate['source_entity_instance'], candidate['target_entity_instance'],
               candidate['relation'], dense_config)
        if key not in self._channel_affinities:
            try:
                self.config = replace(config, dense=0.)
                labels, sparse = super().facet_affinities(candidate, anchors)
                self.config = dense_config
                dense_labels, dense = super().facet_affinities(candidate, anchors)
                assert labels == dense_labels
            finally:
                self.config = config
            self._channel_affinities[key] = (labels, sparse, dense)
        labels, sparse, dense = self._channel_affinities[key]
        return labels, weighted_rrf(sparse, dense, config.dense)

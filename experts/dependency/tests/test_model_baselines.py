from __future__ import annotations

import numpy as np
import pandas as pd
from dependency_expert.model.baselines import majority_class_predict, parrot_predict


def test_majority_class_predict_cases() -> None:
    assert np.array_equal(majority_class_predict(np.array([], dtype=int), 3), np.array([0, 0, 0]))
    assert np.array_equal(
        majority_class_predict(np.array([0, 0, 1], dtype=int), 2), np.array([0, 0])
    )
    assert np.array_equal(
        majority_class_predict(np.array([1, 1, 0], dtype=int), 2), np.array([1, 1])
    )
    assert np.array_equal(majority_class_predict(np.array([0, 1], dtype=int), 2), np.array([1, 1]))


def test_parrot_predict_is_strictly_causal_per_group() -> None:
    df = pd.DataFrame(
        {
            "repository": ["org/a", "org/a", "org/a", "org/b", "org/a"],
            "workflow_path": ["ci.yml", "ci.yml", "lint.yml", "ci.yml", "ci.yml"],
            "y_dep": [1, 0, 1, 1, 0],
        }
    )
    train_idx = np.array([0, 1], dtype=int)
    test_idx = np.array([2, 3, 4], dtype=int)

    preds = parrot_predict(df, train_idx, test_idx, default_label=0)
    # idx 2: ("org/a", "lint.yml") unseen -> default 0
    # idx 3: ("org/b", "ci.yml") unseen -> default 0
    # idx 4: ("org/a", "ci.yml") last seen at idx 1 -> 0
    assert np.array_equal(preds, np.array([0, 0, 0]))

    # Now test echoing a positive prior outcome from idx 0 to idx 1
    preds_echo = parrot_predict(df, np.array([0], dtype=int), np.array([1, 4], dtype=int))
    assert np.array_equal(preds_echo, np.array([1, 0]))

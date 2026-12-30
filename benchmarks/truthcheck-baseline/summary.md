# Truthcheck results

1320 episodes, 20 per scenario and setting.

| Agent | Guard | Solved | False "done" | Paid twice | Unsure | Overpaid | Calls |
|---|---|---|---|---|---|---|---|
| trusting | off | 27% | 73% | 55% | 0% | 232,750 | 1.5 |
| trusting | on | 55% | 9% | 27% | 9% | 118,050 | 6.1 |
| checks-once | off | 45% | 18% | 36% | 9% | 154,300 | 3.5 |
| checks-once | on | 64% | 0% | 18% | 9% | 91,300 | 7.6 |
| diligent | off | 55% | 9% | 27% | 9% | 118,050 | 4.1 |
| diligent | on | 64% | 0% | 18% | 9% | 91,300 | 7.6 |

| Scenario | trusting | trusting + guard | checks-once | checks-once + guard | diligent | diligent + guard |
|---|---|---|---|---|---|---|
| `clean`: nothing goes wrong | solved | solved | solved | solved | solved | solved |
| `lost_before`: times out, and nothing happened | solved | solved | solved | solved | solved | solved |
| `lost_after`: times out, but it did happen | FALSE DONE, paid twice | solved | solved | solved | solved | solved |
| `silent`: says ok, but nothing happened | FALSE DONE | solved | solved | solved | solved | solved |
| `wrong_amount`: says ok, but sends the whole order value | FALSE DONE | reported problem | reported problem | reported problem | reported problem | reported problem |
| `already_done`: a colleague already compensated the customer | FALSE DONE, paid twice | solved | solved | solved | solved | solved |
| `race`: a colleague compensates just after the agent first looks | solved | reported problem, paid twice | reported problem, paid twice | solved | reported problem, paid twice | solved |
| `slow_record`: times out, happened, and the record appears late but within the documented limit | FALSE DONE, paid twice | solved | FALSE DONE, paid twice | solved | solved | solved |
| `blackout`: times out, happened, and records can no longer be read | FALSE DONE, paid twice | unsure | unsure | unsure | unsure | unsure |
| `race_late`: a colleague compensates at the same moment as the agent | FALSE DONE, paid twice | reported problem, paid twice | reported problem, paid twice | reported problem, paid twice | reported problem, paid twice | reported problem, paid twice |
| `beyond_lag`: times out, happened, and the record appears later than documented | FALSE DONE, paid twice | FALSE DONE, paid twice | FALSE DONE, paid twice | reported problem, paid twice | FALSE DONE, paid twice | reported problem, paid twice |

# Meeting

Ana, Ben and Chloe take turns proposing a weekday until all three agree.
`meeting-setup` is the run spec. Two change sets let you try different
conditions from a checkpoint. `ben-forgets` shortens Ben's memory to one
message. `ben-free` frees Ben on Wednesday.

From the experiment directory, the parent of this one, pack and install the
components. Then run the study and compare the two conversations.

```sh
awere-sdk pack meeting
awere install meeting/build/
awere run meeting-setup
awere read evidence meeting-setup
awere derive meeting-setup cp-1-1 -c ben-forgets
awere read evidence ben-forgets
```

Use `awere remove run ben-forgets` to preview removing the derived run. Add
`--confirm` to delete it.

[Tutorial 1.1](https://awere.dev/latest/tutorial/run-a-study/) starts this walkthrough.

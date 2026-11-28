// One email as a page sized to the Paper Pro screen (1620 × 2160 px at 229 ppi),
// so it opens at 100% with nothing to zoom. inbox.py fills in sys.inputs.data.
#let m = json(sys.inputs.data)

#let ink = luma(15)
#let soft = luma(95)
#let mono = "IBM Plex Mono"
#let small(body, fill: soft) = text(font: mono, size: 6.4pt, tracking: 0.06em, fill: fill, body)

#set document(title: m.subject, author: m.from_name)
#set page(
  width: 179.7mm,
  height: 239.6mm,
  margin: (left: 19mm, right: 19mm, top: 17mm, bottom: 17mm),
  footer: context {
    let n = counter(page).final().first()
    if n > 1 {
      set align(center)
      small[#counter(page).display() / #n]
    }
  },
)
#set text(font: "Literata 7pt", size: 9.4pt, fill: ink, lang: m.lang, hyphenate: true)
#set par(justify: false, leading: 0.66em, spacing: 1.05em, linebreaks: "optimized")
#set list(marker: [–], indent: 0.2em, body-indent: 0.6em)

// Masthead: date on the left, mailbox on the right, in small tracked mono.
#grid(
  columns: (1fr, auto),
  small(upper(m.date)), small(upper(m.mailbox)),
)
#v(7mm)

#block(width: 92%)[
  #set par(leading: 0.42em)
  #set text(hyphenate: false)
  #text(font: "Literata", weight: "semibold", size: 15.5pt, tracking: -0.01em, m.subject)
]
#v(3.2mm)

#text(style: "italic", m.from_name)#h(0.6em)#small(m.from_addr)
#if m.to != "" [ \ #small[to #m.to]]
#v(2.4mm)
#line(length: 100%, stroke: 0.4pt + ink)
#v(3mm)

#for b in m.blocks {
  if b.kind == "p" {
    par(b.text)
  } else if b.kind == "h" {
    block(above: 1.6em, below: 0.9em, text(weight: "semibold", b.text))
  } else if b.kind == "list" {
    list(..b.items)
  } else if b.kind == "quote" {
    block(
      stroke: (left: 0.5pt + soft),
      inset: (left: 3.2mm, y: 0.6mm),
      above: 1.2em,
      below: 1.2em,
      {
        set text(size: 8.4pt, fill: soft)
        b.text
      },
    )
  } else if b.kind == "pre" {
    block(text(font: mono, size: 7pt, b.text))
  } else if b.kind == "sig" {
    block(above: 1.4em, {
      set text(size: 8.4pt, fill: soft)
      b.text
    })
  }
}

#if m.attachments.len() > 0 {
  v(5mm)
  line(length: 100%, stroke: 0.3pt + soft)
  v(1mm)
  small[#m.attachments.len() #if m.attachments.len() == 1 [ATTACHMENT] else [ATTACHMENTS]]
  for a in m.attachments [ \ #small(fill: ink, a)]
}

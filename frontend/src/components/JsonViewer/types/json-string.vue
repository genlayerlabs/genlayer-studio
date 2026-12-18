<script>
// const REG_LINK = /^\w+:\/\//;

const REG_LINK =
  /^([hH][tT]{2}[pP]:\/\/|[hH][tT]{2}[pP][sS]:\/\/)(([A-Za-z0-9-~]+)\.)+([A-Za-z0-9-~/])+$/;
import { h } from 'vue';
export default {
  name: 'JsonString',
  props: {
    jsonValue: {
      type: String,
      required: true,
    },
  },
  data() {
    return {
      expand: true,
      canExtend: false,
    };
  },
  mounted() {
    if (this.$refs.itemRef.offsetHeight > this.$refs.holderRef.offsetHeight) {
      this.canExtend = true;
    }
  },
  methods: {
    toggle() {
      this.expand = !this.expand;
    },
  },
  render() {
    const value = this.jsonValue;
    const islink = REG_LINK.test(value);
    let domItem;

    if (!this.expand) {
      domItem = {
        class: {
          'jv-ellipsis': true,
        },
        onClick: this.toggle,
        innerText: '...',
      };
    } else {
      domItem = {
        class: {
          'jv-item': true,
          'jv-string': true,
        },
        ref: 'itemRef',
      };
      if (!islink) {
        domItem.innerText = `"${value.toString()}"`;
      }
    }

    const link =
      islink && this.expand
        ? h(
            'a',
            {
              href: value.toString(),
              target: '_blank',
              rel: 'noopener noreferrer',
              class: 'jv-link',
            },
            value.toString(),
          )
        : null;
    return h('span', {}, [
      this.canExtend &&
        h('span', {
          class: {
            'jv-toggle': true,
            open: this.expand,
          },
          onClick: this.toggle,
        }),
      h('span', {
        class: {
          'jv-holder-node': true,
        },
        ref: 'holderRef',
      }),
      h('span', domItem, link ? ['"', link, '"'] : undefined),
    ]);
  },
};
</script>
